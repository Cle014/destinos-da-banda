"""Customer portal: explicit ownership, scoped activation and password recovery."""
import hashlib
import logging
import smtplib
import uuid
from functools import wraps
from urllib.parse import urlsplit

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.tokens import PasswordResetTokenGenerator, default_token_generator
from django.contrib.auth.views import PasswordResetConfirmView, INTERNAL_RESET_SESSION_TOKEN
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from apps.accommodations.access import SESSION_KEY, reservation_key
from apps.accommodations.holds import hold_elapsed
from apps.accommodations.models import Booking, TripOrder
from apps.destinations.models import DestinationVisitBooking
from apps.events.models import EventBooking
from .models import CustomerIdentity

log = logging.getLogger('apps.security')
User = get_user_model()
RESERVATIONS = (Booking, TripOrder, EventBooking, DestinationVisitBooking)
MODEL_LABELS = {model._meta.label_lower: model for model in RESERVATIONS}


class ActivationToken(PasswordResetTokenGenerator):
    key_salt = 'destinos.customer.activation.v1'

    def _make_hash_value(self, user, timestamp):
        return super()._make_hash_value(user, timestamp) + str(user.is_active)


activation_token = ActivationToken()


def private_page(view):
    @never_cache
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
        response['Referrer-Policy'] = 'no-referrer'
        response['Content-Security-Policy'] = (
            "default-src 'self'; style-src 'self'; img-src 'self' data:; "
            "script-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'"
        )
        return response
    return wrapped


class EmailForm(forms.Form):
    email = forms.EmailField(max_length=254, label='Email', widget=forms.EmailInput(
        attrs={'autocomplete': 'email', 'inputmode': 'email', 'autocapitalize': 'none'}))

    def clean_email(self):
        return self.cleaned_data['email'].strip().casefold()


class CustomerLoginForm(forms.Form):
    identifier = forms.CharField(max_length=254, label='Email ou nome de utilizador',
                                 widget=forms.TextInput(attrs={'autocomplete': 'username', 'autocapitalize': 'none'}))
    password = forms.CharField(label='Palavra-passe', strip=False, max_length=1024,
                               widget=forms.PasswordInput(attrs={'autocomplete': 'current-password'}))


def _rate_limited(request, purpose, identifier=''):
    digest = hashlib.sha256(identifier.strip().casefold().encode()).hexdigest()
    ip = hashlib.sha256(request.META.get('REMOTE_ADDR', 'unknown').encode()).hexdigest()
    keys = [(f'customer:{purpose}:ip:{ip}', 12), (f'customer:{purpose}:identity:{digest}', 5)]
    blocked = False
    for key, limit in keys:
        if cache.add(key, 1, 900):
            continue
        try:
            blocked |= cache.incr(key) > limit
        except ValueError:
            blocked |= not cache.add(key, 1, 900)
    return blocked


def _email_enabled():
    origin = urlsplit(settings.CUSTOMER_PUBLIC_BASE_URL)
    return bool(settings.CUSTOMER_EMAIL_ENABLED and origin.scheme == 'https' and origin.netloc
                and not origin.username and not origin.password and origin.path in ('', '/')
                and not origin.query and not origin.fragment)


def _send_link(identity, purpose):
    user = identity.user
    namespace = 'customer_activate' if purpose == 'activate' else 'customer_reset_confirm'
    token_generator = activation_token if purpose == 'activate' else default_token_generator
    url = settings.CUSTOMER_PUBLIC_BASE_URL.rstrip('/') + reverse('core:' + namespace,
        kwargs={'uidb64': urlsafe_base64_encode(force_bytes(user.pk)), 'token': token_generator.make_token(user)})
    subject = 'Activar conta — Destinos da Banda' if purpose == 'activate' else 'Recuperar palavra-passe — Destinos da Banda'
    body = ('Para continuar, abra o endereço abaixo. O link é temporário e não deve ser partilhado. '
            'Se não iniciou este pedido, ignore a mensagem.\n\n' + url)
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [identity.email_normalized], fail_silently=False)
    except (OSError, smtplib.SMTPException):
        # Do not log recipients, SMTP responses, URLs, or tokens.
        log.warning('customer_email_delivery_failed action=%s', purpose)


def _verified_identity(email):
    return CustomerIdentity.objects.select_related('user').filter(
        email_normalized=email, verified_at__isnull=False, user__is_active=True,
        user__is_staff=False, user__is_superuser=False, user__email__iexact=email,
    ).first()


def _verified_user(user):
    return bool(user and user.is_active and not user.is_staff and not user.is_superuser and
                CustomerIdentity.objects.filter(user=user, verified_at__isnull=False,
                    email_normalized=user.email.casefold()).exists())


def _pending_identity(email):
    # Never attach an email to a staff or legacy account based only on address.
    try:
        with transaction.atomic():
            identity = CustomerIdentity.objects.select_related('user').filter(email_normalized=email).first()
            if identity:
                user = identity.user
                if not identity.verified_at and not user.is_active and not user.is_staff and not user.is_superuser and not user.has_usable_password() and user.email.casefold() == email:
                    return identity
                return None
            if User.objects.filter(email__iexact=email).exists():
                return None
            user = User(username='customer_' + uuid.uuid4().hex, email=email, is_active=False)
            user.set_unusable_password()
            user.save()
            return CustomerIdentity.objects.create(user=user, email_normalized=email)
    except IntegrityError:
        return None


@private_page
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('email')
def customer_register(request):
    if request.user.is_authenticated:
        return redirect('core:customer_home')
    enabled = _email_enabled()
    form = EmailForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST':
        if not enabled:
            return render(request, 'core/customer_email.html', {'form': form, 'enabled': False, 'mode': 'register'}, status=503)
        if form.is_valid():
            email = form.cleaned_data['email']
            if _rate_limited(request, 'activate', email):
                return HttpResponse('Demasiados pedidos. Tente novamente mais tarde.', status=429)
            identity = _pending_identity(email)
            if identity:
                _send_link(identity, 'activate')
            return render(request, 'core/customer_email_done.html', {'mode': 'register'})
    return render(request, 'core/customer_email.html', {'form': form, 'enabled': enabled, 'mode': 'register'})


@private_page
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('new_password1', 'new_password2')
def customer_activate(request, uidb64, token):
    if request.user.is_authenticated:
        return redirect('core:customer_home')
    if not _email_enabled():
        return render(request, 'core/customer_invalid.html', status=503)
    try:
        uid = int(force_str(urlsafe_base64_decode(uidb64)))
        if uid < 1 or uid > 2**63-1:
            raise ValueError
    except (ValueError, TypeError, OverflowError, UnicodeError):
        return render(request, 'core/customer_invalid.html', status=400)

    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=uid, is_active=False, is_staff=False, is_superuser=False).first()
        identity = CustomerIdentity.objects.filter(user_id=uid, verified_at__isnull=True).first()
        actual = request.session.get('customer_activation_token') if token == 'confirm' else token
        if not user or not identity or user.has_usable_password() or user.email.casefold() != identity.email_normalized or not actual or not activation_token.check_token(user, actual):
            return render(request, 'core/customer_invalid.html', status=400)
        if token != 'confirm':
            if request.method != 'GET':
                return render(request, 'core/customer_invalid.html', status=400)
            request.session['customer_activation_token'] = token
            return redirect('core:customer_activate', uidb64=uidb64, token='confirm')
        form = SetPasswordForm(user, request.POST if request.method == 'POST' else None)
        if request.method == 'POST' and _rate_limited(request, 'activate-confirm', str(uid)):
            return HttpResponse('Demasiados pedidos. Tente novamente mais tarde.', status=429)
        if request.method == 'POST' and form.is_valid():
            user = form.save()
            user.is_active = True
            user.save(update_fields=['is_active'])
            identity.verified_at = timezone.now()
            identity.save(update_fields=['verified_at'])
            request.session.pop('customer_activation_token', None)
            messages.success(request, 'Conta activada. Já pode iniciar sessão.')
            return redirect('core:customer_login')
    return render(request, 'core/customer_password.html', {'form': form, 'mode': 'activate'})


@private_page
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('identifier', 'password')
def customer_login(request):
    if request.user.is_authenticated:
        return redirect('core:customer_home')
    form = CustomerLoginForm(request.POST if request.method == 'POST' else None)
    if form.is_valid() and request.method == 'POST':
        identifier = form.cleaned_data['identifier'].strip()
        if _rate_limited(request, 'login', identifier):
            return HttpResponse('Demasiadas tentativas. Tente novamente mais tarde.', status=429)
        # Existing provisioned non-staff accounts can still use their username.
        # Email login is reserved for verified customer identities.
        identity = _verified_identity(identifier.casefold()) if '@' in identifier else None
        username = identity.user.username if identity else identifier
        user = authenticate(request, username=username, password=form.cleaned_data['password'])
        if user and user.is_active and not user.is_staff and not user.is_superuser:
            # Django rotates the anonymous session key and preserves session-held guest proof.
            login(request, user)
            request.session.set_expiry(None)
            return redirect('core:customer_home')
        form.add_error(None, 'Não foi possível iniciar sessão com estes dados.')
    return render(request, 'core/customer_login.html', {'form': form, 'email_enabled': _email_enabled()})


@private_page
@require_POST
def customer_logout(request):
    if request.user.is_authenticated and not request.user.is_staff and not request.user.is_superuser:
        logout(request)
    return redirect('core:customer_home')


@private_page
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('email')
def customer_reset(request):
    if request.user.is_authenticated:
        return redirect('core:customer_home')
    enabled = _email_enabled()
    form = EmailForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST':
        if not enabled:
            return render(request, 'core/customer_email.html', {'form': form, 'enabled': False, 'mode': 'reset'}, status=503)
        if form.is_valid():
            email = form.cleaned_data['email']
            if _rate_limited(request, 'reset', email):
                return HttpResponse('Demasiados pedidos. Tente novamente mais tarde.', status=429)
            identity = _verified_identity(email)
            if identity and identity.user.has_usable_password():
                _send_link(identity, 'reset')
            return render(request, 'core/customer_email_done.html', {'mode': 'reset'})
    return render(request, 'core/customer_email.html', {'form': form, 'enabled': enabled, 'mode': 'reset'})


class CustomerResetConfirm(PasswordResetConfirmView):
    template_name = 'core/customer_password.html'
    success_url = reverse_lazy('core:customer_login')
    extra_context = {'mode': 'reset'}
    post_reset_login = False

    def get_user(self, uidb64):
        user = super().get_user(uidb64)
        return user if _verified_user(user) else None

    @transaction.atomic
    def form_valid(self, form):
        user = User.objects.select_for_update().get(pk=self.user.pk)
        if not _verified_user(user) or not default_token_generator.check_token(
                user, self.request.session.get(INTERNAL_RESET_SESSION_TOKEN, '')):
            return render(self.request, 'core/customer_invalid.html', status=409)
        form.user = user
        messages.success(self.request, 'Palavra-passe actualizada. Inicie sessão.')
        return super().form_valid(form)


@private_page
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('new_password1', 'new_password2')
def customer_reset_confirm(request, uidb64, token):
    if request.user.is_authenticated:
        return redirect('core:customer_home')
    if not _email_enabled():
        return render(request, 'core/customer_invalid.html', status=503)
    if request.method == 'POST' and _rate_limited(request, 'reset-confirm', uidb64[:128]):
        return HttpResponse('Demasiados pedidos. Tente novamente mais tarde.', status=429)
    return CustomerResetConfirm.as_view()(request, uidb64=uidb64, token=token)


def _session_keys(request):
    keys = request.session.get(SESSION_KEY, [])
    return [key for key in keys[-50:] if isinstance(key, str) and len(key) <= 150] if isinstance(keys, list) else []


def _session_owned(request, *, lock=False):
    for key in _session_keys(request):
        parts = key.split(':')
        if len(parts) != 3 or parts[0] not in MODEL_LABELS or not parts[1].isdigit() or len(parts[1]) > 18:
            continue
        qs = MODEL_LABELS[parts[0]].objects.filter(pk=int(parts[1]), customer__isnull=True, reference_code=parts[2])
        if lock:
            qs = qs.select_for_update()
        obj = qs.first()
        if obj is not None and reservation_key(obj) == key:
            yield obj


def _summary(obj):
    title, start, end, cost, kind, url = '', None, None, None, '', None
    expired = False
    if isinstance(obj, TripOrder):
        title, start, end, cost, kind = obj.get_province_display() if hasattr(obj, 'get_province_display') else obj.province.title(), obj.start_date, obj.end_date, obj.total_aoa, 'Jornada'
        url = reverse('routes:order_detail', args=[obj.reference_code])
        holds = list(obj.items.all())
        expired = bool(holds and obj.payment_status == 'awaiting' and not hasattr(obj, 'payment_intent')
                       and all(hold_elapsed(i) or i.status == 'cancelled' for i in holds)
                       and any(hold_elapsed(i) for i in holds))
    elif isinstance(obj, Booking):
        title, start, end, cost, kind = obj.accommodation.name, obj.check_in, obj.check_out, obj.total_price_aoa, 'Alojamento'
    elif isinstance(obj, EventBooking):
        title, start, cost, kind = obj.event.title, obj.selected_date, obj.total_price_aoa, 'Evento'
    else:
        title, start, cost, kind = obj.destination.name, obj.visit_date, obj.total_price_aoa, 'Visita'
    if not isinstance(obj, TripOrder):
        expired = hold_elapsed(obj)
    return {'title': title, 'start': start, 'end': end, 'cost': cost, 'kind': kind, 'url': url,
            'reference': obj.reference_code, 'state': 'expired' if expired else obj.status,
            'status': 'Prazo expirado' if expired else obj.get_status_display(), 'expires': getattr(obj, 'hold_expires_at', None) if obj.status == 'pending' and not expired else None,
            'created': obj.created_at}


@private_page
@require_http_methods(['GET'])
def customer_home(request):
    user = request.user
    customer = user.is_authenticated and user.is_active and not user.is_staff and not user.is_superuser
    guest = list(_session_owned(request))
    owned = []
    if customer:
        for model in RESERVATIONS:
            qs = model.objects.filter(customer=user).order_by('-created_at')
            if model == TripOrder:
                qs = qs.prefetch_related('items')
            owned.extend(qs[:50])
    records = [_summary(obj) for obj in owned + guest]
    records.sort(key=lambda r: r['created'], reverse=True)
    return render(request, 'core/customer_home.html', {
        'customer': customer, 'guest_count': len(guest), 'records': records, 'email_enabled': _email_enabled(),
    })


@private_page
@require_POST
@transaction.atomic
def customer_claim(request):
    user = request.user
    if not user.is_authenticated or not user.is_active or user.is_staff or user.is_superuser:
        return HttpResponse('Inicie sessão como cliente.', status=403)
    count = 0
    # No client-supplied references or IDs; only exact server-side session proof.
    # Sorting prevents two claim operations acquiring multiple row locks out of order.
    keys = sorted(_session_keys(request))
    request.session[SESSION_KEY] = keys
    for obj in _session_owned(request, lock=True):
        count += type(obj).objects.filter(pk=obj.pk, customer__isnull=True).update(customer=user)
    request.session.pop(SESSION_KEY, None)
    log.info('customer_claimed_reservations user_id=%s count=%s', user.pk, count)
    messages.success(request, f'{count} pedido(s) associado(s) à sua conta.')
    return redirect('core:customer_home')
