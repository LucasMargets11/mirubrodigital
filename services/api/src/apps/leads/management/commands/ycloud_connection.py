"""YC-1: administración de conexiones YCloud (solo superadmin, auditado).

Secretos (API key de YCloud y secreto de firma del webhook): NUNCA por
argumentos de línea de comandos (quedan en el historial). Se leen de las
variables `YCLOUD_API_KEY` / `YCLOUD_WEBHOOK_SECRET` o de stdin
(`--secrets-stdin`: primera línea API key, segunda línea secreto; una línea
vacía = no rotar ese valor). Nunca se imprimen.

Operaciones (una por invocación):
  --preflight                     solo lectura: compatibilidad de 0024 y canales no identificables
  --status --business-id N        solo lectura, sin secretos
  --link ...                      alta administrativa (canal + conexión)
  --rotate --connection-id ID     nueva generación de credenciales
  --revoke --connection-id ID     revocación local terminal (desactiva el canal)
  --approve-autoreply / --withdraw-autoreply --connection-id ID
  --clear-restriction --connection-id ID
  --set-display-phone --channel-id ID --display-phone +549...   (canales de Meta)
  --attest-echo-capability --key-id K --contract-version N --build-ref REF
  --revoke-attestation --attestation-id ID
"""
from __future__ import annotations

import json
import os
import sys

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.business.models import Business

from ...models import AgentInstance, YCloudConnection
from ...services import ycloud_connections as yc

OPERATIONS = (
    'preflight', 'status', 'link', 'rotate', 'revoke', 'approve_autoreply', 'withdraw_autoreply',
    'clear_restriction', 'set_display_phone', 'attest_echo_capability', 'revoke_attestation',
)


class Command(BaseCommand):
    help = 'Administra conexiones YCloud (YC-1). Ver el docstring del módulo.'

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        for op in OPERATIONS:
            group.add_argument(f'--{op.replace("_", "-")}', dest=op, action='store_true')
        parser.add_argument('--actor-email')
        parser.add_argument('--reason')
        parser.add_argument('--business-id', type=int)
        parser.add_argument('--agent-instance', help='external_id de la AgentInstance')
        parser.add_argument('--phone-number-id', help='phone_number_id REAL de Meta')
        parser.add_argument('--waba-id')
        parser.add_argument('--display-phone', help='E.164 sin espacios')
        parser.add_argument('--webhook-endpoint-id')
        parser.add_argument('--data-authorization-ref', help='Referencia a la autorización escrita (sin datos personales)')
        parser.add_argument('--confirm-data-processing-reviewed', action='store_true')
        parser.add_argument('--secrets-stdin', action='store_true')
        parser.add_argument('--connection-id')
        parser.add_argument('--channel-id')
        parser.add_argument('--key-id')
        parser.add_argument('--contract-version', type=int)
        parser.add_argument('--build-ref')
        parser.add_argument('--attestation-id')

    def handle(self, *args, **opts):
        op = next(name for name in OPERATIONS if opts[name])
        try:
            getattr(self, f'_{op}')(opts)
        except yc.YCloudError as exc:
            raise CommandError(f'{exc.code}: {exc}') from None

    # ── helpers ────────────────────────────────────────────────────────────

    def _actor(self, opts):
        email = opts.get('actor_email')
        if not email:
            raise CommandError('--actor-email es obligatorio.')
        actor = get_user_model().objects.filter(email__iexact=email).first()
        if actor is None:
            raise CommandError('Actor inexistente.')
        return actor

    @staticmethod
    def _require(opts, *names):
        missing = [f'--{n.replace("_", "-")}' for n in names if opts.get(n) in (None, '')]
        if missing:
            raise CommandError(f'Faltan: {", ".join(missing)}.')

    def _secrets(self, opts, *, required: bool) -> tuple[str | None, str | None]:
        if opts['secrets_stdin']:
            lines = sys.stdin.read().splitlines()
            api_key = (lines[0].strip() if len(lines) > 0 else '') or None
            secret = (lines[1].strip() if len(lines) > 1 else '') or None
        else:
            api_key = os.environ.get('YCLOUD_API_KEY') or None
            secret = os.environ.get('YCLOUD_WEBHOOK_SECRET') or None
        if required and (api_key is None or secret is None):
            raise CommandError('Faltan secretos: YCLOUD_API_KEY y YCLOUD_WEBHOOK_SECRET, o --secrets-stdin.')
        return api_key, secret

    def _ok(self, message: str) -> None:
        self.stdout.write(self.style.SUCCESS(message))

    # ── operaciones ────────────────────────────────────────────────────────

    def _preflight(self, opts):
        self.stdout.write(json.dumps(yc.identity_preflight(), indent=2, sort_keys=True))

    def _status(self, opts):
        self._require(opts, 'business_id')
        rows = []
        for connection in YCloudConnection.objects.filter(business_id=opts['business_id']).select_related('channel'):
            rows.append({'connection_id': str(connection.pk), 'channel_id': str(connection.channel_id),
                         **yc.admin_block(connection.channel)})
        self.stdout.write(json.dumps(rows, indent=2, sort_keys=True))

    def _link(self, opts):
        self._require(opts, 'business_id', 'agent_instance', 'phone_number_id', 'waba_id', 'display_phone',
                      'webhook_endpoint_id', 'data_authorization_ref', 'reason')
        actor = self._actor(opts)
        business = Business.objects.filter(pk=opts['business_id']).first()
        instance = AgentInstance.objects.filter(external_id=opts['agent_instance']).first()
        if business is None or instance is None:
            raise CommandError('Comercio o instancia inexistente.')
        api_key, secret = self._secrets(opts, required=True)
        result = yc.link_ycloud_connection(
            business=business, agent_instance=instance, phone_number_id=opts['phone_number_id'],
            waba_id=opts['waba_id'], display_phone_e164=opts['display_phone'],
            webhook_endpoint_id=opts['webhook_endpoint_id'], api_key=api_key, webhook_secret=secret,
            data_processing_authorization_ref=opts['data_authorization_ref'],
            data_processing_reviewed=bool(opts['confirm_data_processing_reviewed']), actor=actor,
            reason=opts['reason'],
        )
        self._ok(
            f'Conexión YCloud {result.connection.pk} (canal {result.channel.pk}) vinculada. '
            f'endpoint_ref={result.connection.endpoint_ref}. Atención automática: apagada.'
        )

    def _rotate(self, opts):
        self._require(opts, 'connection_id', 'reason')
        api_key, secret = self._secrets(opts, required=False)
        connection = yc.rotate_ycloud_credentials(
            connection_id=opts['connection_id'], actor=self._actor(opts), reason=opts['reason'],
            api_key=api_key, webhook_secret=secret,
        )
        self._ok(f'Conexión {connection.pk}: generación {connection.credential_generation}. '
                 'Revocar la credencial anterior en YCloud (paso manual).')

    def _revoke(self, opts):
        self._require(opts, 'connection_id', 'reason')
        connection = yc.revoke_ycloud_connection(
            connection_id=opts['connection_id'], actor=self._actor(opts), reason=opts['reason'],
        )
        self._ok(f'Conexión {connection.pk}: {connection.status}. No se borró nada en YCloud.')

    def _approve_autoreply(self, opts):
        self._require(opts, 'connection_id', 'reason')
        connection = yc.approve_autoreply(connection_id=opts['connection_id'], actor=self._actor(opts),
                                          reason=opts['reason'])
        self._ok(f'Aprobación registrada para la generación {connection.autoreply_approved_generation}. '
                 f'Bloqueo vigente: {yc.autoreply_block(connection.channel) or "ninguno"}.')

    def _withdraw_autoreply(self, opts):
        self._require(opts, 'connection_id', 'reason')
        yc.withdraw_autoreply(connection_id=opts['connection_id'], actor=self._actor(opts), reason=opts['reason'])
        self._ok('Aprobación retirada.')

    def _clear_restriction(self, opts):
        self._require(opts, 'connection_id', 'reason')
        yc.clear_restriction(connection_id=opts['connection_id'], actor=self._actor(opts), reason=opts['reason'])
        self._ok('Restricción levantada. La aprobación de respuestas automáticas debe registrarse de nuevo.')

    def _set_display_phone(self, opts):
        self._require(opts, 'channel_id', 'display_phone', 'reason')
        channel = yc.set_channel_display_phone(
            channel_id=opts['channel_id'], display_phone_e164=opts['display_phone'], actor=self._actor(opts),
            reason=opts['reason'],
        )
        self._ok(f'Canal {channel.pk}: número visible registrado.')

    def _attest_echo_capability(self, opts):
        self._require(opts, 'key_id', 'contract_version', 'build_ref', 'reason')
        attestation = yc.attest_echo_capability(
            credential_key_id=opts['key_id'], contract_version=opts['contract_version'],
            build_ref=opts['build_ref'], actor=self._actor(opts), reason=opts['reason'],
        )
        self._ok(f'Atestación {attestation.pk} registrada.')

    def _revoke_attestation(self, opts):
        self._require(opts, 'attestation_id', 'reason')
        yc.revoke_echo_capability(attestation_id=opts['attestation_id'], actor=self._actor(opts),
                                  reason=opts['reason'])
        self._ok('Atestación revocada.')
