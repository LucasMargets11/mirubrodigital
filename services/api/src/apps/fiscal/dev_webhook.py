"""Receptor de webhooks de TusFacturasAPP para **desarrollo** (API DEV).

- Solo existe con DEBUG o en el proceso dedicado (`config.settings_webhook_dev`,
  DEBUG=False, una sola ruta) y con `TUSFACTURAS_DEV_WEBHOOK_TOKEN` cargado en el
  archivo privado; si no, responde 404. El token nunca se registra.
- Autentica con `TF-WebhookToken` (comparación de tiempo constante). Sin token
  válido: 401 y no se guarda nada.
- Guarda el evento en PostgreSQL **antes** de responder 200. Si no puede
  guardar, responde 500 para que el proveedor reintente.
- Tolera duplicados: la clave es `hook_id` (o el hash del cuerpo si falta); una
  repetición incrementa `deliveries` y responde 200.
- Es solo un aviso: no cambia el estado de ningún comprobante. Hay que conciliar.
"""
from __future__ import annotations

import hashlib
import hmac
import json

from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from .dev_credentials import dev_receiver_enabled, load_dev_webhook_token
from .models import ElectronicVoucher, FiscalWebhookEvent

MAX_BODY_BYTES = 64 * 1024
RAW_EXCERPT_CHARS = 2000


@method_decorator(csrf_exempt, name='dispatch')
class DevTusFacturasWebhookView(View):
    http_method_names = ['post']

    def post(self, request):
        expected = load_dev_webhook_token() if dev_receiver_enabled() else ''
        if not expected:
            return HttpResponse(status=404)
        received = request.headers.get('TF-WebhookToken', '')
        if not received or not hmac.compare_digest(received.encode(), expected.encode()):
            return HttpResponse(status=401)
        body = request.body or b''
        if len(body) > MAX_BODY_BYTES:
            return HttpResponse(status=413)

        text = body.decode('utf-8', errors='replace')
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            data = None
        clean = _strip_token(data, expected) if data is not None else None
        hook_id = str((data or {}).get('hook_id') or '').strip()[:128]
        dedupe_key = f'hook:{hook_id}' if hook_id else 'sha256:' + hashlib.sha256(body).hexdigest()
        reference = str((data or {}).get('external_reference') or '').strip()[:255]

        try:
            with transaction.atomic():
                voucher = ElectronicVoucher.objects.filter(external_reference=reference).first() if reference else None
                event, created = FiscalWebhookEvent.objects.get_or_create(
                    dedupe_key=dedupe_key,
                    defaults={
                        'environment': 'dev', 'hook_id': hook_id,
                        'resource': str((data or {}).get('recurso') or '')[:32],
                        'event': str((data or {}).get('evento') or '')[:32],
                        'external_reference': reference, 'attempt_number': _int((data or {}).get('intento')),
                        'voucher': voucher, 'payload': clean,
                        'raw_excerpt': '' if data is not None else text.replace(expected, '[redactado]')[:RAW_EXCERPT_CHARS],
                    },
                )
                if not created:
                    FiscalWebhookEvent.objects.filter(pk=event.pk).update(deliveries=F('deliveries') + 1)
        except IntegrityError:
            # Carrera entre dos entregas iguales: la otra ya lo guardó.
            if not FiscalWebhookEvent.objects.filter(dedupe_key=dedupe_key).exists():
                return HttpResponse(status=500)
            created = False
        except Exception:  # noqa: BLE001 — sin guardar no se confirma: el proveedor reintenta.
            return HttpResponse(status=500)
        if created and voucher is not None and event.event in ('emitido', 'error'):
            # Solo adelanta la próxima conciliación; el estado no cambia.
            try:
                from .dev_operations import note_webhook
                note_webhook(voucher.pk)
            except Exception:  # noqa: BLE001 — el evento ya está guardado.
                pass
        return JsonResponse({'ok': True, 'duplicate': not created})


def _strip_token(value, token: str):
    if isinstance(value, dict):
        return {k: _strip_token(v, token) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_token(v, token) for v in value]
    if isinstance(value, str) and token and token in value:
        return '[redactado]'
    return value


def _int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None
