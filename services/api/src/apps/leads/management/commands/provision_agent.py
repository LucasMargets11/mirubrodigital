"""Aprovisionamiento manual de la integración con el agente de WhatsApp (AGENT 02A).

Crea/reutiliza, en una sola transacción:
  - AgentInstance  (--external-id, --name)
  - AgentCredential (--key-id; secreto cifrado con AGENT_SECRET_ENCRYPTION_KEY)
  - AgentChannel   (--business-id + --phone-number-id [--provider])

  python manage.py provision_agent --external-id dental-agent-prod --name "Dental agent prod"
  AGENT_PROVISION_SECRET=... python manage.py provision_agent --external-id dental-agent-prod --key-id k1
  python manage.py provision_agent --external-id dental-agent-prod --key-id k1 --secret-stdin < secret.txt
  python manage.py provision_agent --external-id dental-agent-prod --business-id 42 --phone-number-id 1234567890

El secreto NUNCA se acepta como argumento (quedaría en el historial del shell):
se lee de la env `AGENT_PROVISION_SECRET` o, con `--secret-stdin`, de stdin
(prompt oculto con getpass si stdin es una terminal). Nunca se imprime.

Autorizaciones de WhatsApp (PROD-04B; solo personal de plataforma, `--actor-email`):

  # Crear una autorización del Business y asociarla al canal (token por stdin)
  python manage.py provision_agent --external-id X --business-id 42 --phone-number-id 123 \
      --waba-id 456 --create-whatsapp-authorization --whatsapp-token-stdin --actor-email ops@x
  # Asociar el canal a una autorización existente (p. ej. compartida)
  ... --business-id 42 --phone-number-id 123 --waba-id 456 --whatsapp-authorization-id <uuid> --actor-email ops@x
  # Rotar (token nuevo por stdin/env) o revocar localmente
  python manage.py provision_agent --rotate-whatsapp-authorization <uuid> --whatsapp-token-stdin --actor-email ops@x
  python manage.py provision_agent --revoke-whatsapp-authorization <uuid> --actor-email ops@x

Alcance de la instancia (compartida por defecto):

  # Dedicarla a un negocio: solo operará canales de ese negocio. Se rechaza si
  # la instancia ya tiene canales (activos o históricos) de otro negocio.
  python manage.py provision_agent --external-id X --dedicated-business-id 42
  # Volverla compartida
  python manage.py provision_agent --external-id X --shared-instance

Suspensión (falla cerrada, también para imágenes sin aislamiento):

  # ANTES de volver a una imagen que no respete dedicated_business, con el bot
  # detenido: is_enabled=False y TODAS sus credenciales revocadas.
  python manage.py provision_agent --external-id X --suspend-instance
  # Solo con una versión que aplique el aislamiento: rechaza si hay canales de
  # otro negocio. No reactiva credenciales: crear una nueva (--key-id k2).
  python manage.py provision_agent --external-id X --resume-instance
  # Un canal de otro negocio (activo o histórico) impide dedicar o rehabilitar:
  # desactivarlo NO alcanza. Se corrige moviéndolo, desactivado, a una
  # instancia que sirva a su negocio (con auditoría; no se borra historia):
  python manage.py provision_agent --reassign-channel <uuid> --to-instance Y \
      --reason "..." --actor-email ops@x

Credenciales HMAC del agente y clave de cifrado (PROD-13D):

  # Rotación sin corte: alta de la nueva (--key-id k2), el bot pasa a k2, y luego
  python manage.py provision_agent --retire-credential k1   # sigue aceptada (ventana)
  python manage.py provision_agent --revoke-credential k1   # deja de aceptarse
  # Cambio de AGENT_SECRET_ENCRYPTION_KEY (la anterior en ..._PREVIOUS):
  python manage.py provision_agent --reencrypt-secrets

El token de Meta, igual que el secreto, nunca va por argumento: env
`WHATSAPP_PROVISION_TOKEN` o `--whatsapp-token-stdin`. Revocar o rotar acá NO
lo revoca ante Meta. `--platform-whatsapp-authorization` crea una
autorización sin dueño (excepcional).

Idempotente para desarrollo: re-ejecutar con los mismos datos no duplica nada.
Una key_id existente no se re-cifra ni se rota (rotar = nueva --key-id). Un
phone_number_id activo en otro Business/instancia es un error (reasignar =
desactivar el canal anterior a mano y volver a correr).
"""
from __future__ import annotations

import getpass
import os
import sys

from django.contrib.auth import get_user_model
from django.utils.dateparse import parse_datetime

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from apps.business.models import Business
from django.utils import timezone

from apps.leads.crypto import (
    AgentSecretEncryptionError, decrypt_agent_secret, is_current_key_ciphertext, reencrypt_agent_secret,
)
from apps.leads.models import AgentChannel, AgentCredential, AgentInstance, WhatsAppAuthorization
from apps.leads.services import agent_instance_scope as scope
from apps.leads.services import whatsapp_authorizations as wa

SECRET_ENV = 'AGENT_PROVISION_SECRET'
SECRET_MIN_LENGTH = 32
WHATSAPP_TOKEN_ENV = 'WHATSAPP_PROVISION_TOKEN'


class Command(BaseCommand):
    help = 'Crea/configura AgentInstance, AgentCredential y AgentChannel (el secreto se lee de env o stdin).'

    def add_arguments(self, parser):
        parser.add_argument('--external-id', help='agent_instance_id del contrato ([a-z0-9-]{3,64})')
        parser.add_argument('--name', help='Nombre interno de la instancia (default: external-id)')
        parser.add_argument('--key-id', help='key_id público de la credencial a crear')
        parser.add_argument(
            '--secret-stdin', action='store_true',
            help=f'Leer el secreto de stdin (oculto si es terminal) en vez de la env {SECRET_ENV}',
        )
        parser.add_argument('--business-id', type=int)
        scope_group = parser.add_mutually_exclusive_group()
        scope_group.add_argument('--dedicated-business-id', type=int,
                                 help='Dedicar la instancia a este negocio (solo operará sus canales)')
        scope_group.add_argument('--shared-instance', action='store_true',
                                 help='Volver la instancia compartida (cualquier negocio)')
        state_group = parser.add_mutually_exclusive_group()
        state_group.add_argument('--suspend-instance', action='store_true',
                                 help='Deshabilitar la instancia y revocar todas sus credenciales (antes de un rollback)')
        state_group.add_argument('--resume-instance', action='store_true',
                                 help='Rehabilitar una instancia suspendida (requiere alcance consistente)')
        parser.add_argument('--reassign-channel', metavar='CHANNEL_UUID',
                            help='Mover un canal DESACTIVADO a --to-instance (corrige un canal ajeno con auditoría)')
        parser.add_argument('--to-instance', metavar='EXTERNAL_ID')
        parser.add_argument('--reason', help='Motivo (obligatorio con --reassign-channel; queda auditado)')
        # YC-1: los canales YCloud se crean SOLO con `ycloud_connection --link`
        # (credenciales propias, identidad verificada y conexión en la misma transacción).
        parser.add_argument(
            '--provider', choices=[AgentChannel.Provider.WHATSAPP_CLOUD], default=AgentChannel.Provider.WHATSAPP_CLOUD,
        )
        parser.add_argument('--phone-number-id')
        # ── PROD-04B: autorizaciones de WhatsApp ──
        parser.add_argument('--actor-email', help='Personal de plataforma que ejecuta (superadmin/operations)')
        parser.add_argument('--waba-id', help='WhatsApp Business Account del número')
        parser.add_argument('--create-whatsapp-authorization', action='store_true')
        parser.add_argument('--platform-whatsapp-authorization', action='store_true',
                            help='Crear la autorización SIN dueño (plataforma; excepcional)')
        parser.add_argument('--whatsapp-authorization-id', help='Asociar el canal a esta autorización existente')
        parser.add_argument('--rotate-whatsapp-authorization', metavar='UUID')
        parser.add_argument('--revoke-whatsapp-authorization', metavar='UUID')
        parser.add_argument('--whatsapp-expires-at', help='Vencimiento ISO 8601 con zona (opcional)')
        parser.add_argument(
            '--whatsapp-token-stdin', action='store_true',
            help=f'Leer el token de Meta de stdin en vez de la env {WHATSAPP_TOKEN_ENV}',
        )
        # ── PROD-13D: rotación de credenciales y de la clave de cifrado ──
        parser.add_argument('--retire-credential', metavar='KEY_ID',
                            help='active → retiring (sigue aceptada); exige otra credencial active')
        parser.add_argument('--revoke-credential', metavar='KEY_ID',
                            help='active/retiring → revoked (deja de aceptarse de inmediato)')
        parser.add_argument('--reencrypt-secrets', action='store_true',
                            help='Re-cifra todos los secretos guardados con AGENT_SECRET_ENCRYPTION_KEY')
        parser.add_argument('--verify-secrets', action='store_true',
                            help='Solo lectura: comprueba que las claves configuradas descifren todo (PROD-13E)')

    def handle(self, *args, **opts):
        lifecycle = [k for k in ('retire_credential', 'revoke_credential', 'reencrypt_secrets', 'verify_secrets')
                     if opts[k]]
        if lifecycle:
            if len(lifecycle) > 1:
                raise CommandError('Una sola operación por ejecución (retirar, revocar, re-cifrar o verificar).')
            if opts['reencrypt_secrets']:
                return self._reencrypt_secrets()
            if opts['verify_secrets']:
                return self._verify_secrets()
            return self._credential_status(
                opts['retire_credential'] or opts['revoke_credential'], revoke=bool(opts['revoke_credential']),
            )
        if opts['suspend_instance'] or opts['resume_instance']:
            return self._instance_state(opts)
        if opts['reassign_channel'] or opts['to_instance']:
            return self._reassign_channel(opts)
        maintenance = opts['rotate_whatsapp_authorization'] or opts['revoke_whatsapp_authorization']
        if maintenance:
            return self._maintenance(opts)
        if not opts['external_id']:
            raise CommandError('--external-id es obligatorio para aprovisionar.')
        if (opts['business_id'] is None) != (opts['phone_number_id'] is None):
            raise CommandError('--business-id y --phone-number-id van juntos.')
        if opts['secret_stdin'] and not opts['key_id']:
            raise CommandError('--secret-stdin requiere --key-id.')
        linking = opts['create_whatsapp_authorization'] or opts['whatsapp_authorization_id']
        if opts['create_whatsapp_authorization'] and opts['whatsapp_authorization_id']:
            raise CommandError('Usar --create-whatsapp-authorization o --whatsapp-authorization-id, no ambos.')
        if linking and (opts['business_id'] is None or not opts['waba_id']):
            raise CommandError('Asociar WhatsApp requiere --business-id, --phone-number-id y --waba-id.')
        if opts['platform_whatsapp_authorization'] and not opts['create_whatsapp_authorization']:
            raise CommandError('--platform-whatsapp-authorization solo con --create-whatsapp-authorization.')
        if opts['whatsapp_token_stdin'] and opts['secret_stdin']:
            raise CommandError('Un solo secreto por stdin: usar la env para el otro.')
        actor = self._actor(opts) if linking else None

        try:
            with transaction.atomic():
                instance = self._instance(opts)
                if opts['dedicated_business_id'] is not None or opts['shared_instance']:
                    instance = self._scope(instance, opts)
                if opts['key_id']:
                    self._credential(instance, opts)
                if opts['business_id'] is not None:
                    channel = self._channel(instance, opts)
                    if linking:
                        self._link_whatsapp(channel, actor, opts)
        except IntegrityError as exc:
            # Carrera con otra alta concurrente: no se filtra el detalle SQL.
            raise CommandError('Conflicto de unicidad al aprovisionar (reintentar y revisar el estado).') from exc
        except AgentSecretEncryptionError as exc:
            raise CommandError(str(exc)) from exc
        except wa.WhatsAppAuthorizationError as exc:
            raise CommandError(f'{exc.code}: {exc}') from exc

    # ── WhatsApp (PROD-04B) ────────────────────────────────────────────────

    def _actor(self, opts):
        email = (opts['actor_email'] or '').strip()
        if not email:
            raise CommandError('Las operaciones de WhatsApp requieren --actor-email.')
        users = list(get_user_model().objects.filter(email__iexact=email)[:2])
        if len(users) != 1:
            raise CommandError('--actor-email no identifica a un único usuario.')
        return users[0]

    def _expires_at(self, opts):
        raw = opts['whatsapp_expires_at']
        if not raw:
            return None
        value = parse_datetime(raw)
        if value is None:
            raise CommandError('--whatsapp-expires-at no es una fecha ISO 8601 válida.')
        return value

    def _read_token(self, opts) -> str:
        return self._read_value(
            stdin=opts['whatsapp_token_stdin'], env=WHATSAPP_TOKEN_ENV, flag='--whatsapp-token-stdin',
            prompt='Token de Meta (no se muestra): ', min_length=wa.TOKEN_MIN_LENGTH,
        )

    def _link_whatsapp(self, channel: AgentChannel, actor, opts) -> None:
        if opts['create_whatsapp_authorization']:
            platform = opts['platform_whatsapp_authorization']
            token = self._read_token(opts)
            authorization = wa.create_whatsapp_authorization(
                token=token, actor=actor, platform=platform,
                owner_business=None if platform else channel.business, expires_at=self._expires_at(opts),
            )
            del token
            self.stdout.write(self.style.SUCCESS(f'WhatsAppAuthorization creada: {authorization}'))
            authorization_id = authorization.pk
        else:
            authorization_id = opts['whatsapp_authorization_id']
        wa.associate_channel(
            channel_id=channel.pk, authorization_id=authorization_id, waba_id=opts['waba_id'], actor=actor,
        )
        self.stdout.write(self.style.SUCCESS(f'AgentChannel {channel.pk} asociado a WhatsAppAuthorization {authorization_id}'))

    def _maintenance(self, opts) -> None:
        if opts['rotate_whatsapp_authorization'] and opts['revoke_whatsapp_authorization']:
            raise CommandError('Rotar o revocar, no ambos.')
        actor = self._actor(opts)
        try:
            if opts['revoke_whatsapp_authorization']:
                authorization = wa.revoke_whatsapp_authorization(
                    authorization_id=opts['revoke_whatsapp_authorization'], actor=actor,
                )
                self.stdout.write(self.style.SUCCESS(f'Revocada localmente: {authorization}'))
            else:
                token = self._read_token(opts)
                authorization = wa.rotate_whatsapp_authorization(
                    authorization_id=opts['rotate_whatsapp_authorization'], token=token, actor=actor,
                    expires_at=self._expires_at(opts),
                )
                del token
                self.stdout.write(self.style.SUCCESS(f'Rotada: {authorization}'))
        except wa.WhatsAppAuthorizationError as exc:
            raise CommandError(f'{exc.code}: {exc}') from exc
        except (ValidationError, ValueError) as exc:
            raise CommandError('Identificador de autorización inválido.') from exc
        except AgentSecretEncryptionError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.WARNING(
            '  Solo local: el token anterior sigue válido ante Meta hasta revocarlo allá.'
        ))

    # ── PROD-13D: ciclo de vida de credenciales y clave de cifrado ─────────

    def _credential_status(self, key_id: str, *, revoke: bool) -> None:
        with transaction.atomic():
            credential = AgentCredential.objects.select_for_update().filter(key_id=key_id).first()
            if credential is None:
                raise CommandError(f'No existe la credencial {key_id}.')
            if credential.status == AgentCredential.Status.REVOKED:
                self.stdout.write(f'{credential} ya estaba revocada: sin cambios.')
                return
            others = AgentCredential.objects.select_for_update().filter(
                agent_instance_id=credential.agent_instance_id,
            ).exclude(pk=credential.pk)
            if revoke:
                credential.status = AgentCredential.Status.REVOKED
                credential.revoked_at = timezone.now()
            else:
                if credential.status == AgentCredential.Status.RETIRING:
                    self.stdout.write(f'{credential} ya estaba en retiro: sin cambios.')
                    return
                # Retirar sin reemplazo dejaría al agente sin credencial al revocar
                if not others.filter(status=AgentCredential.Status.ACTIVE).exists():
                    raise CommandError(
                        f'{key_id} es la única credencial activa de su instancia: dar de alta la nueva '
                        '(--external-id ... --key-id <nueva>) antes de retirarla.'
                    )
                credential.status = AgentCredential.Status.RETIRING
            credential.save(update_fields=['status', 'revoked_at'])
            accepted = others.exclude(status=AgentCredential.Status.REVOKED).count()
        self.stdout.write(self.style.SUCCESS(f'{credential}'))
        if revoke and accepted == 0:
            self.stdout.write(self.style.WARNING(
                '  La instancia quedó SIN credenciales aceptadas: el agente recibirá 401 hasta dar de alta otra.'
            ))

    def _reencrypt_secrets(self) -> None:
        """Todos los secretos cifrados pasan a la clave actual, en una sola
        transacción: si uno falla (clave anterior ausente o dato corrupto) no
        cambia ninguno. Solo se informan cantidades."""
        counts = {}
        try:
            with transaction.atomic():
                for model, field in ((AgentCredential, 'encrypted_secret'),
                                     (WhatsAppAuthorization, 'encrypted_access_token')):
                    changed = current = 0
                    for pk, ciphertext in model.objects.select_for_update().values_list('pk', field):
                        if is_current_key_ciphertext(ciphertext):
                            current += 1
                            continue
                        model.objects.filter(pk=pk).update(**{field: reencrypt_agent_secret(ciphertext)})
                        changed += 1
                    counts[model.__name__] = (changed, current)
                    # Antes de confirmar: la clave actual sola descifra todo
                    if not all(is_current_key_ciphertext(c) for c in model.objects.values_list(field, flat=True)):
                        raise AgentSecretEncryptionError(f'{model.__name__}: quedó un secreto sin la clave actual.')
        except AgentSecretEncryptionError as exc:
            raise CommandError(f'{exc} Nada se modificó.') from exc
        for name, (changed, current) in counts.items():
            self.stdout.write(self.style.SUCCESS(f'{name}: {changed} re-cifrados, {current} ya con la clave actual'))
        self.stdout.write('  Verificado: todos se descifran con la clave actual. Ya se puede quitar '
                          'AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS (y reiniciar api/worker).')

    def _verify_secrets(self) -> None:
        """PROD-13E: tras restaurar un backup, ¿la clave recuperada descifra
        todos los secretos de la base? Solo lectura (ni bloqueos ni escrituras);
        informa cantidades por modelo, nunca valores, ids ni texto cifrado.
        Falla si alguno no se descifra con ninguna clave configurada."""
        failed = 0
        for model, field in ((AgentCredential, 'encrypted_secret'),
                             (WhatsAppAuthorization, 'encrypted_access_token')):
            current = previous = broken = 0
            for ciphertext in model.objects.values_list(field, flat=True).iterator():
                if is_current_key_ciphertext(ciphertext):
                    current += 1
                    continue
                try:
                    decrypt_agent_secret(ciphertext)
                except AgentSecretEncryptionError:
                    broken += 1
                else:
                    previous += 1
            failed += broken
            line = (f'{model.__name__}: {current} con la clave actual, {previous} solo con la anterior, '
                    f'{broken} NO descifrables')
            self.stdout.write(self.style.ERROR(line) if broken else self.style.SUCCESS(line))
        if failed:
            raise CommandError(f'{failed} secreto(s) no se descifran con las claves configuradas '
                               '(¿clave Fernet de otro entorno o de otro momento?).')
        self.stdout.write('  Verificado: todos los secretos se descifran. Nada se modificó.')

    # ── AgentInstance ──────────────────────────────────────────────────────

    def _instance(self, opts) -> AgentInstance:
        external_id = opts['external_id']
        instance = AgentInstance.objects.filter(external_id=external_id).first()
        if instance is not None:
            if opts['name'] and opts['name'] != instance.name:
                self.stdout.write(self.style.WARNING('  AgentInstance existente: --name ignorado (no se renombra).'))
            if not instance.is_enabled:
                self.stdout.write(self.style.WARNING('  AgentInstance deshabilitada (is_enabled=False).'))
            self.stdout.write(
                f'AgentInstance existente: id={instance.pk} external_id={instance.external_id} '
                f'{self._describe_scope(instance)}'
            )
            return instance

        instance = AgentInstance(external_id=external_id, name=opts['name'] or external_id)
        self._validate(instance)
        instance.save()
        self.stdout.write(self.style.SUCCESS(f'AgentInstance creada: id={instance.pk} external_id={instance.external_id}'))
        return instance

    def _reassign_channel(self, opts) -> None:
        if not (opts['reassign_channel'] and opts['to_instance'] and (opts['reason'] or '').strip()):
            raise CommandError('--reassign-channel requiere --to-instance, --reason y --actor-email.')
        if opts['external_id'] or opts['business_id'] or opts['phone_number_id'] or opts['key_id']:
            raise CommandError('--reassign-channel no se combina con otras operaciones.')
        actor = self._actor(opts)
        target = AgentInstance.objects.filter(external_id=opts['to_instance']).first()
        if target is None:
            raise CommandError(f"AgentInstance {opts['to_instance']} no existe.")
        try:
            channel = scope.reassign_channel(
                channel_id=opts['reassign_channel'], target_instance_id=target.pk, actor=actor, reason=opts['reason'],
            )
        except AgentChannel.DoesNotExist as exc:
            raise CommandError('El canal no existe.') from exc
        except (ValidationError, ValueError) as exc:
            raise CommandError(f'Canal inválido: {exc}') from exc
        except scope.AgentInstanceScopeError as exc:
            raise CommandError(f'{exc.code}: {exc}') from exc
        except wa.WhatsAppAuthorizationError as exc:
            raise CommandError(f'{exc.code}: {exc}') from exc
        self.stdout.write(self.style.SUCCESS(
            f'AgentChannel {channel.pk} (business {channel.business_id}) reasignado a {target.external_id} '
            f'{self._describe_scope(target)}; auditado.'
        ))

    def _instance_state(self, opts) -> None:
        others = [k for k in ('key_id', 'secret_stdin', 'business_id', 'phone_number_id', 'dedicated_business_id',
                              'shared_instance', 'create_whatsapp_authorization', 'whatsapp_authorization_id')
                  if opts.get(k)]
        if not opts['external_id'] or others:
            raise CommandError('--suspend-instance/--resume-instance van solo con --external-id.')
        instance = AgentInstance.objects.filter(external_id=opts['external_id']).first()
        if instance is None:
            raise CommandError(f"AgentInstance {opts['external_id']} no existe.")
        if opts['suspend_instance']:
            instance, revoked = scope.suspend_instance(instance_id=instance.pk)
            self.stdout.write(self.style.WARNING(
                f'AgentInstance {instance.external_id} SUSPENDIDA {self._describe_scope(instance)}: '
                f'is_enabled=False, {revoked} credencial(es) revocada(s) ahora.'
            ))
            return
        try:
            instance = scope.resume_instance(instance_id=instance.pk)
        except scope.AgentInstanceScopeError as exc:
            raise CommandError(f'{exc.code}: {exc}') from exc
        active = instance.credentials.filter(status=AgentCredential.Status.ACTIVE).count()
        self.stdout.write(self.style.SUCCESS(
            f'AgentInstance {instance.external_id} rehabilitada {self._describe_scope(instance)}; '
            f'credenciales activas: {active}.'
        ))
        if not active:
            self.stdout.write(self.style.WARNING(
                '  Sin credencial activa: crear una nueva con --key-id <nuevo> --secret-stdin.'
            ))

    @staticmethod
    def _describe_scope(instance: AgentInstance) -> str:
        if instance.is_dedicated:
            return f'(dedicada al negocio {instance.dedicated_business_id})'
        return '(compartida)'

    def _scope(self, instance: AgentInstance, opts) -> AgentInstance:
        business = None
        if opts['dedicated_business_id'] is not None:
            business = Business.objects.filter(pk=opts['dedicated_business_id']).first()
            if business is None:
                raise CommandError(f'Business {opts["dedicated_business_id"]} no existe.')
        try:
            instance, changed = scope.set_instance_scope(instance_id=instance.pk, business=business)
        except scope.AgentInstanceScopeError as exc:
            raise CommandError(f'{exc.code}: {exc}') from exc
        message = f'AgentInstance {instance.external_id} {self._describe_scope(instance)}'
        self.stdout.write(self.style.SUCCESS(message) if changed else f'{message}: sin cambios')
        return instance

    # ── AgentCredential ────────────────────────────────────────────────────

    def _credential(self, instance: AgentInstance, opts) -> AgentCredential:
        key_id = opts['key_id']
        credential = AgentCredential.objects.filter(key_id=key_id).first()
        if credential is not None:
            if credential.agent_instance_id != instance.pk:
                raise CommandError(f'key_id {key_id} ya pertenece a otra AgentInstance.')
            self.stdout.write(
                f'AgentCredential existente: key_id={credential.key_id} status={credential.status} '
                '(secreto sin cambios; rotar = nueva --key-id)'
            )
            return credential

        secret = self._read_secret(opts)
        credential = AgentCredential(agent_instance=instance, key_id=key_id)
        credential.set_secret(secret)
        del secret
        self._validate(credential, exclude=['encrypted_secret'])
        credential.save()
        self.stdout.write(self.style.SUCCESS(f'AgentCredential creada: key_id={credential.key_id} status={credential.status}'))
        return credential

    def _read_secret(self, opts) -> str:
        return self._read_value(
            stdin=opts['secret_stdin'], env=SECRET_ENV, flag='--secret-stdin', prompt='Secreto del agente (no se muestra): ',
            min_length=SECRET_MIN_LENGTH,
        )

    @staticmethod
    def _read_value(*, stdin: bool, env: str, flag: str, prompt: str, min_length: int) -> str:
        """Secreto desde stdin (oculto si es terminal) o env; nunca argv ni stdout."""
        if stdin:
            value = getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.readline()
            value = value.rstrip('\r\n')
        else:
            value = os.environ.get(env, '')
        if not value:
            raise CommandError(f'Falta el secreto: definir {env} o usar {flag}.')
        if len(value) < min_length:
            raise CommandError(f'El secreto debe tener al menos {min_length} caracteres.')
        return value

    # ── AgentChannel ───────────────────────────────────────────────────────

    def _channel(self, instance: AgentInstance, opts) -> AgentChannel:
        business = Business.objects.filter(pk=opts['business_id']).first()
        if business is None:
            raise CommandError(f'Business {opts["business_id"]} no existe.')

        # Bloquea la instancia (carrera con un cambio de alcance) y exige que
        # una dedicada sea de este negocio, también para un canal existente.
        instance = scope.lock_instance_for_channel(instance.pk)
        try:
            scope.require_instance_serves(instance, business.pk)
        except scope.AgentInstanceScopeError as exc:
            raise CommandError(f'{exc.code}: {exc}') from exc

        provider, phone_number_id = opts['provider'], opts['phone_number_id']
        active = (
            AgentChannel.objects.select_for_update()
            .filter(provider=provider, phone_number_id=phone_number_id, is_active=True)
            .first()
        )
        if active is not None:
            if active.business_id == business.pk and active.agent_instance_id == instance.pk:
                self.stdout.write(f'AgentChannel activo existente: id={active.pk}')
                return active
            raise CommandError(
                f'{provider}:{phone_number_id} ya está activo en otro canal (id={active.pk}). '
                'Desactivarlo primero para reasignar.'
            )

        # PROD-14: el número no puede estar vinculado o en alta por Embedded
        # Signup en otro comercio (la misma regla que `associate_channel`; el
        # error se traduce a CommandError en `handle`).
        wa.require_waba_isolation(business, '', {phone_number_id}, strict=False)
        channel = AgentChannel(
            provider=provider, phone_number_id=phone_number_id, agent_instance=instance, business=business,
        )
        self._validate(channel)
        channel.save()
        self.stdout.write(self.style.SUCCESS(
            f'AgentChannel creado: id={channel.pk} {provider}:{phone_number_id} → business {business.pk}'
        ))
        return channel

    @staticmethod
    def _validate(obj, exclude=None) -> None:
        try:
            obj.full_clean(exclude=exclude, validate_constraints=False)
        except ValidationError as exc:
            raise CommandError(f'Datos inválidos: {exc.message_dict}') from exc
