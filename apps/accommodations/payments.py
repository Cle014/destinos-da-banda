"""Internal contract for a future independently verified PSP adapter.

The customer cannot create intents or submit settlement evidence. The signed
adapter route is disabled by default; it never initiates transactions, sends
refunds, or marks a TripOrder paid. Real settlement is deliberately out of scope.
"""
import hashlib
import hmac
import json
import re
import time
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import RequestDataTooBig, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import PaymentEvent, PaymentIntent, TripOrder

IDENTIFIER = re.compile(r'[A-Za-z0-9_.:-]{1,120}')
AMOUNT = re.compile(r'(?:0|[1-9][0-9]{0,11})\.[0-9]{2}')
MAX_BODY = 4096
MAX_SKEW = 300


class PaymentConflict(ValidationError):
    pass


def _configured_provider():
    provider = getattr(settings, 'PAYMENT_ADAPTER_PROVIDER', '')
    secret = getattr(settings, 'PAYMENT_ADAPTER_SECRET', '')
    if (not getattr(settings, 'PAYMENT_ADAPTER_ENABLED', False)
            or not re.fullmatch(r'[a-z0-9-]{1,50}', provider)
            or len(secret) < 32):
        raise Http404('Integração de pagamento indisponível.')
    return provider, secret


@transaction.atomic
def register_intent(*, order_id, external_id, provider, amount):
    """Adapter-only operation, after explicit reconciliation of allocated services."""
    expected, _ = _configured_provider()
    if provider != expected or not isinstance(external_id, str) or not IDENTIFIER.fullmatch(external_id):
        raise PaymentConflict('Identificador de integração inválido.')
    if (not isinstance(amount, Decimal) or not amount.is_finite() or not 0 < amount <= Decimal('999999999999.99')
            or amount != amount.quantize(Decimal('.01'))):
        raise PaymentConflict('Montante inválido.')
    order = TripOrder.objects.select_for_update().get(pk=order_id)
    items = order.items.exclude(status='cancelled')
    if (order.payment_status != 'awaiting' or order.status != 'confirmed'
            or order.total_aoa != amount or not items.exists()
            or items.exclude(inventory_managed=True, status='confirmed').exists()):
        raise PaymentConflict('Jornada não elegível para reconciliação.')
    existing = PaymentIntent.objects.filter(order=order).first()
    if existing:
        if (existing.provider, existing.external_id, existing.amount) == (provider, external_id, amount):
            return existing
        raise PaymentConflict('A jornada já possui uma intenção distinta.')
    return PaymentIntent.objects.create(order=order, provider=provider, external_id=external_id, amount=amount)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicated key')
        result[key] = value
    return result


def _decode(raw):
    event = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs)
    expected = {'event_id', 'external_id', 'kind', 'amount', 'currency'}
    if not isinstance(event, dict) or set(event) != expected or not all(isinstance(v, str) for v in event.values()):
        raise ValueError('Invalid schema')
    if (not IDENTIFIER.fullmatch(event['event_id']) or not IDENTIFIER.fullmatch(event['external_id'])
            or event['kind'] not in ('captured', 'refunded') or event['currency'] != 'AOA'
            or not AMOUNT.fullmatch(event['amount']) or Decimal(event['amount']) <= 0):
        raise ValueError('Invalid event')
    return event


@transaction.atomic
def _reconcile(provider, event):
    # Lock the intent, then check unique event ID and state in the same transaction.
    # Canonical digest avoids conflicts due solely to JSON field ordering.
    digest = hashlib.sha256(json.dumps(event, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    intent = PaymentIntent.objects.select_for_update().filter(provider=provider, external_id=event['external_id']).first()
    if intent is None:
        raise PaymentConflict('Intenção desconhecida.')
    previous = PaymentEvent.objects.filter(provider=provider, event_id=event['event_id']).first()
    if previous:
        if previous.intent_id == intent.pk and hmac.compare_digest(previous.payload_digest, digest):
            return 'duplicate'
        raise PaymentConflict('Identificador de evento reutilizado.')
    if intent.amount != Decimal(event['amount']) or intent.currency != event['currency']:
        raise PaymentConflict('Montante ou moeda divergente.')
    transition = {'captured': 'pending', 'refunded': 'captured'}
    if intent.state != transition[event['kind']]:
        raise PaymentConflict('Transição financeira inválida.')
    if event['kind'] == 'captured':
        order = TripOrder.objects.select_for_update().get(pk=intent.order_id)
        items = order.items.exclude(status='cancelled')
        if (order.status != 'confirmed' or order.total_aoa != intent.amount
                or order.payment_status != 'awaiting' or not items.exists()
                or items.exclude(inventory_managed=True, status='confirmed').exists()):
            raise PaymentConflict('Jornada alterada antes da reconciliação.')
    # No inference of payment from order/reference, and no mutation of customer-facing state.
    PaymentEvent.objects.create(intent=intent, provider=provider, event_id=event['event_id'],
                                kind=event['kind'], amount=intent.amount, payload_digest=digest)
    intent.state = event['kind']
    intent.save(update_fields=['state', 'updated_at'])
    return 'recorded'


@csrf_exempt  # Server-to-server only, authenticated by HMAC, not by browser cookies.
@require_POST
@never_cache
def settlement_webhook(request):
    provider, secret = _configured_provider()
    try:
        raw = request.body
    except RequestDataTooBig:
        return JsonResponse({'error': 'body_too_large'}, status=413)
    if len(raw) > MAX_BODY:
        return JsonResponse({'error': 'body_too_large'}, status=413)
    if request.content_type != 'application/json':
        return JsonResponse({'error': 'invalid_content_type'}, status=415)
    ts = request.headers.get('X-Payment-Timestamp', '')
    signature = request.headers.get('X-Payment-Signature', '')
    if not re.fullmatch(r'[0-9]{1,12}', ts) or not re.fullmatch(r'[a-f0-9]{64}', signature):
        return JsonResponse({'error': 'invalid_signature'}, status=401)
    if abs(int(time.time()) - int(ts)) > MAX_SKEW:
        return JsonResponse({'error': 'invalid_signature'}, status=401)
    expected = hmac.new(secret.encode(), ts.encode() + b'.' + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return JsonResponse({'error': 'invalid_signature'}, status=401)
    try:
        event = _decode(raw)
    except (ValueError, UnicodeError, RecursionError):
        return JsonResponse({'error': 'invalid_event'}, status=400)
    try:
        result = _reconcile(provider, event)
    except (PaymentConflict, IntegrityError):
        return JsonResponse({'error': 'reconciliation_conflict'}, status=409)
    return JsonResponse({'status': result})
