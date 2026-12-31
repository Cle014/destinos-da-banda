import datetime
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accommodations.access import SESSION_KEY, reservation_key
from apps.accommodations.models import Accommodation, Booking, TripOrder
from .media import PersistentMediaStorage, public_image
from .models import CustomerIdentity

User = get_user_model()
PASSWORD = 'Example-only-pass-246!'
NEW_PASSWORD = 'Another-example-pass-357!'


class CustomerPortalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.start = timezone.localdate()+datetime.timedelta(days=3)
        self.acc=Accommodation.objects.create(name='Alojamento de ensaio', province='huambo', city='Huambo',
            description='Ensaio', short_description='Ensaio', total_units=3,max_guests=2,price_per_night_aoa=100)
        self.booking=Booking.objects.create(accommodation=self.acc,check_in=self.start,check_out=self.start+datetime.timedelta(days=1),
            guest_name='Cliente de ensaio',guest_email='guest@example.invalid',guest_phone='DEMO',guests_count=1)
        self.other=Booking.objects.create(accommodation=self.acc,check_in=self.start,check_out=self.start+datetime.timedelta(days=1),
            guest_name='Outro ensaio',guest_email='other@example.invalid',guest_phone='DEMO',guests_count=1)

    def guest_session(self, client, booking):
        session=client.session
        session[SESSION_KEY]=[reservation_key(booking)]
        session.save()

    def test_guest_list_is_private_no_reference_search_and_no_cache(self):
        self.guest_session(self.client,self.booking)
        url=reverse('core:customer_home')
        res=self.client.get(url)
        self.assertContains(res,self.booking.reference_code)
        self.assertNotContains(res,self.other.reference_code)
        self.assertNotContains(res,self.booking.guest_email)
        self.assertIn('no-store',res['Cache-Control'])
        self.assertEqual(res['Referrer-Policy'],'no-referrer')
        self.assertIn('noindex',res['X-Robots-Tag'])
        self.assertNotContains(Client().get(url,{'reference':self.booking.reference_code}),self.booking.reference_code)

    def test_claim_requires_account_and_only_uses_session_proof(self):
        self.guest_session(self.client,self.booking)
        self.assertEqual(self.client.post(reverse('core:customer_claim')).status_code,403)
        user=User.objects.create_user(username='customer-legacy-test',password=PASSWORD)
        response=self.client.post(reverse('core:customer_login'),{'identifier':user.username,'password':PASSWORD})
        self.assertEqual(response.status_code,302)
        self.assertIsNone(Booking.objects.get(pk=self.booking.pk).customer_id)
        self.client.post(reverse('core:customer_claim'),{'reference':self.other.reference_code})
        self.booking.refresh_from_db(); self.other.refresh_from_db()
        self.assertEqual(self.booking.customer_id,user.pk)
        self.assertIsNone(self.other.customer_id)
        second=Client();second.force_login(user)
        self.assertContains(second.get(reverse('core:customer_home')),self.booking.reference_code)
        stranger=Client();stranger.force_login(User.objects.create_user(username='stranger'))
        self.assertNotContains(stranger.get(reverse('core:customer_home')),self.booking.reference_code)

    def test_customer_logout_post_only_and_staff_cannot_login_here(self):
        staff=User.objects.create_user(username='staff-test',password=PASSWORD,is_staff=True)
        response=self.client.post(reverse('core:customer_login'),{'identifier':staff.username,'password':PASSWORD})
        self.assertContains(response,'Não foi possível iniciar sessão')
        self.assertNotIn('_auth_user_id',self.client.session)
        user=User.objects.create_user(username='customer-test',password=PASSWORD)
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse('core:customer_logout')).status_code,405)
        self.client.post(reverse('core:customer_logout'))
        self.assertNotIn('_auth_user_id',self.client.session)

    def test_csrf_required_for_claim(self):
        client=Client(enforce_csrf_checks=True)
        client.force_login(User.objects.create_user(username='csrf-test'))
        self.assertEqual(client.post(reverse('core:customer_claim')).status_code,403)

    @override_settings(CUSTOMER_EMAIL_ENABLED=False)
    def test_email_features_disabled(self):
        for route in ('customer_register','customer_reset'):
            response=self.client.post(reverse('core:'+route),{'email':'customer@example.invalid'})
            self.assertEqual(response.status_code,503)
        self.assertFalse(CustomerIdentity.objects.exists())

    @override_settings(CUSTOMER_EMAIL_ENABLED=True,CUSTOMER_PUBLIC_BASE_URL='https://example.invalid',
                       EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',DEFAULT_FROM_EMAIL='noreply@example.invalid')
    def test_activation_reset_tokens_one_time_and_verified_email(self):
        email='new-customer@example.invalid'
        response=self.client.post(reverse('core:customer_register'),{'email':email})
        self.assertEqual(response.status_code,200)
        identity=CustomerIdentity.objects.get(email_normalized=email)
        self.assertFalse(identity.user.is_active);self.assertFalse(identity.user.has_usable_password())
        link=urlsplit(re.search(r'https://\S+',mail.outbox[-1].body).group()).path
        follow=self.client.get(link)
        self.assertEqual(follow.status_code,302)
        self.assertFalse(User.objects.get(pk=identity.user_id).is_active) # GET is not activation
        confirm=follow['Location']
        response=self.client.post(confirm,{'new_password1':PASSWORD,'new_password2':PASSWORD})
        self.assertEqual(response.status_code,302)
        identity.refresh_from_db(); self.assertIsNotNone(identity.verified_at)
        self.assertTrue(User.objects.get(pk=identity.user_id).check_password(PASSWORD))
        self.assertEqual(Client().get(link).status_code,400)
        self.client.post(reverse('core:customer_login'),{'identifier':email,'password':PASSWORD})
        self.assertIn('_auth_user_id',self.client.session)
        self.client.post(reverse('core:customer_logout'))
        self.client.post(reverse('core:customer_reset'),{'email':email})
        reset=urlsplit(re.search(r'https://\S+',mail.outbox[-1].body).group()).path
        response=self.client.get(reset)
        self.assertEqual(response.status_code,302)
        response=self.client.post(response['Location'],{'new_password1':NEW_PASSWORD,'new_password2':NEW_PASSWORD})
        self.assertEqual(response.status_code,302)
        self.assertTrue(User.objects.get(pk=identity.user_id).check_password(NEW_PASSWORD))
        self.assertContains(Client().get(reset),'O link expirou')

    @override_settings(CUSTOMER_EMAIL_ENABLED=True,CUSTOMER_PUBLIC_BASE_URL='https://example.invalid',
                       EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_no_registration_or_reset_for_legacy_or_staff_email(self):
        User.objects.create_user(username='legacy',email='legacy@example.invalid',password=PASSWORD)
        User.objects.create_user(username='staff',email='staff@example.invalid',password=PASSWORD,is_staff=True)
        for email in ('legacy@example.invalid','staff@example.invalid'):
            self.assertEqual(self.client.post(reverse('core:customer_register'),{'email':email}).status_code,200)
            self.assertEqual(self.client.post(reverse('core:customer_reset'),{'email':email}).status_code,200)
        self.assertFalse(CustomerIdentity.objects.exists())
        self.assertEqual(len(mail.outbox),0)

    @override_settings(CUSTOMER_EMAIL_ENABLED=True,CUSTOMER_PUBLIC_BASE_URL='https://example.invalid',
                       EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_rate_limit_and_generic_responses(self):
        for _ in range(5):
            response=self.client.post(reverse('core:customer_reset'),{'email':'unknown@example.invalid'})
            self.assertContains(response,'Pedido recebido')
        self.assertEqual(self.client.post(reverse('core:customer_reset'),{'email':'unknown@example.invalid'}).status_code,429)


class PublicMediaTests(TestCase):
    def test_marker_required_and_raster_only(self):
        from django.test import RequestFactory
        from django.http import Http404
        with tempfile.TemporaryDirectory() as td, override_settings(MEDIA_ROOT=td):
            storage=PersistentMediaStorage(location=td)
            with self.assertRaises(ImproperlyConfigured):
                storage.save('photo.jpg',ContentFile(b'test'))
            marker=Path(td)/'.destinos-media-volume'
            marker.touch()
            storage.save('photo.jpg',ContentFile(b'test-raster-type'))
            storage.save('bad.html',ContentFile(b'<html>'))
            request=RequestFactory().get('/media/photo.jpg')
            res=public_image(request,'photo.jpg')
            self.assertEqual(res['Content-Type'],'image/jpeg')
            self.assertEqual(res['X-Content-Type-Options'],'nosniff')
            res.close()
            for name in ('bad.html','.destinos-media-volume','../secret.jpg'):
                with self.assertRaises(Http404):
                    public_image(request,name)
