"""Leads del agente de WhatsApp (AGENT 02A — fundación del receptor).

Dos dominios separados estructuralmente (ver docs/MIRUBRO_AGENT_RECEIVER_AUDIT.md §8–§9):

- Integración: `AgentInstance` (quién firma), `AgentCredential` (secreto HMAC
  cifrado con Fernet, clave dedicada) y `AgentChannel` (phone_number_id de
  Meta → Business). El tenant SIEMPRE se deriva del canal activo.
- CRM: `Lead` (lo escriben humanos en MiRubro) + `LeadNote`, y
  `LeadAgentState` (réplica del agente, lo escribe solo el sync futuro).

Invariantes que NO se pueden expresar como constraint de DB (cross-table) y
que el receiver service de 02B debe garantizar dentro de su transacción:
- `lead_agent_state.lead.business == lead_agent_state.channel.business`.
- `lead_agent_state.channel.agent_instance == lead_agent_state.agent_instance`.
`LeadAgentState.save()` las verifica igual (patrón `CustomerNote.save()`),
pero `bulk_create`/`update()` no pasan por ahí.
"""
from __future__ import annotations

import datetime as dt
import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import connection, models, transaction
from django.db.models import F, Q

from .crypto import decrypt_agent_secret, encrypt_agent_secret

EXTERNAL_ID_REGEX = r'^[a-z0-9-]{3,64}$'
KEY_ID_REGEX = r'^[A-Za-z0-9_.-]{1,64}$'
PHONE_NUMBER_ID_REGEX = r'^[0-9]{1,32}$'
# PROD-04B: WhatsApp Business Account de Meta (dígitos). Vacío = canal legacy sin dato.
WABA_ID_REGEX = r'^[0-9]{1,32}$'
E164_REGEX = r'^\+[1-9][0-9]{1,14}$'
PAYLOAD_HASH_REGEX = r'^[0-9a-f]{64}$'
# Todo token Fernet empieza con el byte de versión 0x80 + timestamp de 64 bits
# (base64 `gAAAAA` hasta dentro de varios siglos). Barrera barata a nivel DB
# contra persistir el secreto en claro por error.
FERNET_TOKEN_PREFIX = 'gAAAAA'
# YC-1: clave de identidad del número visible (Argentina: +54 9 XXXXXXXXXX y
# +54 XXXXXXXXXX se consideran el MISMO número para detectar colisiones; no
# se reescribe el valor guardado). Misma expresión en PostgreSQL (índice
# único funcional) y en Python (`phone_identity_key`).
PHONE_IDENTITY_PATTERN = r'^\+549([0-9]{10})$'
PHONE_IDENTITY_REPLACEMENT_SQL = r'+54\1'
_PHONE_IDENTITY_RE = re.compile(PHONE_IDENTITY_PATTERN)


def phone_identity_key(e164: str | None) -> str | None:
    """Clave de colisión del número visible (ver `PHONE_IDENTITY_PATTERN`).

    Conservadora: solo une variantes que pueden ser el mismo número; nunca
    decide que un fijo «sin 9» es un móvil (no se normaliza 54 → 549)."""
    if not e164:
        return None
    match = _PHONE_IDENTITY_RE.fullmatch(e164)
    return f'+54{match.group(1)}' if match else e164


class AgentInstance(models.Model):
    """Una instalación/deployment del servicio agente.

    `external_id` es el `agent_instance_id` del contrato (lo que viaja en el
    payload). `id` es interno de MiRubro y nunca se expone al agente.
    `external_id` es inmutable una vez creado (las credenciales, canales y
    leads quedan atados a esa identidad).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    external_id = models.CharField(
        max_length=64, unique=True,
        validators=[RegexValidator(EXTERNAL_ID_REGEX, 'external_id inválido: usar [a-z0-9-], 3 a 64 caracteres.')],
    )
    name = models.CharField(max_length=120)
    is_enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    disabled_at = models.DateTimeField(null=True, blank=True)
    # Instancia dedicada: solo opera canales de este negocio (vacío = compartida).
    # Se cambia solo con `services.agent_instance_scope.set_instance_scope`
    # (valida los canales existentes bajo lock); `AgentChannel.save()` y cada
    # resolución de canal lo verifican y niegan cualquier inconsistencia.
    dedicated_business = models.ForeignKey(
        'business.Business', null=True, blank=True, on_delete=models.PROTECT,
        related_name='dedicated_agent_instances',
    )

    class Meta:
        ordering = ['external_id']
        constraints = [
            models.CheckConstraint(check=Q(external_id__regex=EXTERNAL_ID_REGEX), name='agent_instance_external_id_format'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding and self.pk is not None:
            stored = type(self).objects.filter(pk=self.pk).values_list('external_id', flat=True).first()
            if stored is not None and stored != self.external_id:
                raise ValueError('AgentInstance.external_id is immutable.')
        super().save(*args, **kwargs)

    @property
    def is_dedicated(self) -> bool:
        return self.dedicated_business_id is not None

    def serves_business(self, business_id) -> bool:
        """Compartida: cualquier negocio. Dedicada: solo el suyo."""
        return self.dedicated_business_id is None or self.dedicated_business_id == business_id

    def __str__(self) -> str:
        return f'{self.name} ({self.external_id})'


class AgentCredential(models.Model):
    """Secreto HMAC compartido de una `AgentInstance`.

    El secreto se guarda cifrado (reversible) con `AGENT_SECRET_ENCRYPTION_KEY`;
    nunca en claro. Rotación: nueva credencial `active`, la anterior pasa a
    `retiring` durante la ventana y luego a `revoked`.
    """

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Activa'
        RETIRING = 'retiring', 'En retiro'
        REVOKED = 'revoked', 'Revocada'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent_instance = models.ForeignKey(AgentInstance, related_name='credentials', on_delete=models.CASCADE)
    key_id = models.CharField(
        max_length=64, unique=True,
        validators=[RegexValidator(KEY_ID_REGEX, 'key_id inválido: usar [A-Za-z0-9_.-], 1 a 64 caracteres.')],
    )
    encrypted_secret = models.TextField(editable=False)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(check=Q(key_id__regex=KEY_ID_REGEX), name='agent_credential_key_id_format'),
            models.CheckConstraint(
                check=Q(status__in=['active', 'retiring', 'revoked']), name='agent_credential_status_valid',
            ),
            models.CheckConstraint(
                check=Q(encrypted_secret__startswith=FERNET_TOKEN_PREFIX), name='agent_credential_secret_encrypted',
            ),
            # revoked ⇔ revoked_at informado.
            models.CheckConstraint(
                check=(Q(status='revoked') & Q(revoked_at__isnull=False)) | (~Q(status='revoked') & Q(revoked_at__isnull=True)),
                name='agent_credential_revoked_at_coherent',
            ),
        ]

    def set_secret(self, plaintext: str) -> None:
        self.encrypted_secret = encrypt_agent_secret(plaintext)

    def get_secret(self) -> str:
        return decrypt_agent_secret(self.encrypted_secret)

    def __str__(self) -> str:
        # Nunca incluir el secreto (ni cifrado): __repr__ de Django usa __str__.
        return f'AgentCredential {self.key_id} ({self.status})'


class AgentChannel(models.Model):
    """Número de WhatsApp (phone_number_id de Meta) atendido por una
    `AgentInstance` para un Business.

    YC-1: un `phone_number_id` puede estar activo en UN solo registro a nivel
    global, sin importar el proveedor (antes: por proveedor). Reasignar =
    desactivar el canal anterior + crear uno nuevo.

    `provider='ycloud'` (YC-1): número en coexistencia operado a través de
    YCloud. Sus credenciales viven en `YCloudConnection` (nunca en
    `WhatsAppAuthorization`), exige WABA, número visible y el
    `phone_number_id` REAL de Meta, y su identidad (comercio, instancia,
    número, WABA) es inmutable: reconectar = canal y conexión nuevos (trigger
    `leads_agentchannel_ycloud_guard`, 0024).
    """

    class Provider(models.TextChoices):
        WHATSAPP_CLOUD = 'whatsapp_cloud', 'WhatsApp Cloud API'
        YCLOUD = 'ycloud', 'YCloud (coexistencia)'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.CharField(max_length=32, choices=Provider.choices, default=Provider.WHATSAPP_CLOUD)
    phone_number_id = models.CharField(
        max_length=32,
        validators=[RegexValidator(PHONE_NUMBER_ID_REGEX, 'phone_number_id inválido: solo dígitos, 1 a 32.')],
    )
    agent_instance = models.ForeignKey(AgentInstance, related_name='channels', on_delete=models.PROTECT)
    business = models.ForeignKey('business.Business', related_name='agent_channels', on_delete=models.CASCADE)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)
    # PROD-04B: WABA del número y autorización de Meta con la que se opera.
    # Ambos opcionales: los canales existentes quedan sin datos inventados.
    # Se escriben solo por `services.whatsapp_authorizations`.
    waba_id = models.CharField(
        max_length=32, blank=True, default='',
        validators=[RegexValidator(WABA_ID_REGEX, 'waba_id inválido: solo dígitos, 1 a 32.')],
    )
    whatsapp_authorization = models.ForeignKey(
        'leads.WhatsAppAuthorization', related_name='channels', null=True, blank=True,
        # RESTRICT: no se borra una autorización en uso, salvo en el mismo
        # cascade que borra sus canales (p. ej. al borrar el Business dueño).
        on_delete=models.RESTRICT,
    )
    # PROD-10B2: evidencia de la última verificación en Meta (solo metadatos
    # no secretos, nunca respuestas crudas ni tokens). Ligada a la
    # autorización, su versión, la WABA y el número verificados: se lee solo
    # con `whatsapp_link.channel_meta_verification`, que la descarta si
    # cambió cualquiera de ellos. Histórica: no garantiza conectividad actual.
    meta_verification = models.JSONField(null=True, blank=True, editable=False)
    # YC-1: número visible en E.164. Obligatorio para YCloud; en canales de
    # Meta queda vacío salvo carga explícita (`ycloud_connection
    # --set-display-phone`): un canal activo sin este dato es «no
    # identificable» y bloquea las altas YCloud (ver services.ycloud_connections).
    display_phone_e164 = models.CharField(
        max_length=16, null=True, blank=True,
        validators=[RegexValidator(E164_REGEX, 'Número visible inválido: E.164 (+5493764123456).')],
    )

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['business', 'is_active'], name='agent_channel_business_idx'),
        ]
        constraints = [
            # YC-1: un número de Meta activo en un solo canal, de cualquier proveedor.
            models.UniqueConstraint(
                fields=['phone_number_id'], condition=Q(is_active=True),
                name='agent_channel_active_pnid_any_provider_unique',
            ),
            # YC-1: el mismo número visible (54/549 unificados) activo una sola vez.
            models.UniqueConstraint(
                models.Func(
                    F('display_phone_e164'), models.Value(PHONE_IDENTITY_PATTERN),
                    models.Value(PHONE_IDENTITY_REPLACEMENT_SQL), function='regexp_replace',
                    output_field=models.CharField(),
                ),
                condition=Q(is_active=True) & Q(display_phone_e164__isnull=False),
                name='agent_channel_active_display_phone_unique',
            ),
            models.CheckConstraint(check=Q(phone_number_id__regex=PHONE_NUMBER_ID_REGEX), name='agent_channel_phone_number_id_format'),
            models.CheckConstraint(
                check=Q(provider__in=['whatsapp_cloud', 'ycloud']), name='agent_channel_provider_valid',
            ),
            models.CheckConstraint(
                check=Q(display_phone_e164__isnull=True) | Q(display_phone_e164__regex=E164_REGEX),
                name='agent_channel_display_phone_format',
            ),
            # YC-1: forma de un canal YCloud (sin autorización ni evidencia de Meta).
            models.CheckConstraint(
                check=~Q(provider='ycloud') | (
                    Q(display_phone_e164__isnull=False) & ~Q(waba_id='')
                    & Q(whatsapp_authorization__isnull=True) & Q(meta_verification__isnull=True)
                ),
                name='agent_channel_ycloud_shape',
            ),
            # Un canal activo no puede tener fecha de desactivación.
            models.CheckConstraint(
                check=Q(is_active=False) | Q(deactivated_at__isnull=True), name='agent_channel_active_not_deactivated',
            ),
            models.CheckConstraint(
                check=Q(waba_id='') | Q(waba_id__regex=WABA_ID_REGEX), name='agent_channel_waba_id_format',
            ),
        ]

    def __str__(self) -> str:
        state = 'active' if self.is_active else 'inactive'
        return f'{self.provider}:{self.phone_number_id} → business {self.business_id} ({state})'

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        fields = None if self._state.adding or update_fields is None else set(update_fields)
        # PROD-14: un canal activo no puede tomar una WABA o un número que otro
        # comercio vinculó o está vinculando por Embedded Signup (la WABA de
        # plataforma compartida por la vía asistida sigue permitida). Vale para
        # TODO guardado por el ORM (servicios, admin de Django, shell) y se
        # evalúa bajo el mismo lock por WABA que la vinculación, en el mismo
        # orden (instancia → WABA → fila). Desactivar o guardar evidencia no se
        # bloquea.
        guard_waba = self.is_active and (fields is None or bool(ISOLATION_FIELDS & fields))
        # Instancia dedicada: solo canales de su negocio, al crear el canal o al
        # cambiarle instancia/negocio (también desde el admin de Django). Se
        # bloquea la fila de la instancia (FOR NO KEY UPDATE, el mismo lock que
        # `set_instance_scope`) hasta el commit: una dedicación concurrente
        # espera a este guardado y lo ve, o este guardado espera y la ve. No se
        # exige en otros guardados (p. ej. desactivar o registrar evidencia)
        # para que un canal inconsistente pueda desactivarse; el acceso ya lo
        # niega cada resolución. `update()`/`bulk_create` no pasan por acá.
        guard_instance = fields is None or bool({'agent_instance', 'business'} & fields)
        # Invariante cross-table (PROD-04B): una autorización con dueño solo
        # sirve a canales de ese Business. Las de plataforma (sin dueño) no
        # tienen esta restricción, pero solo se asignan por administración
        # interna. `update()`/`bulk_create` no pasan por acá: usar el servicio.
        if self.whatsapp_authorization_id is not None:
            owner = (
                WhatsAppAuthorization.objects.filter(pk=self.whatsapp_authorization_id)
                .values_list('owner_business_id', flat=True).first()
            )
            if owner is not None and owner != self.business_id:
                raise ValidationError('La autorización de WhatsApp pertenece a otro negocio.')
        if not (guard_instance or guard_waba):
            super().save(*args, **kwargs)
            return
        with transaction.atomic():
            if guard_instance:
                dedicated = (
                    AgentInstance.objects.select_for_update(no_key=True).filter(pk=self.agent_instance_id)
                    .values_list('dedicated_business_id', flat=True).first()
                )
                if dedicated is not None and dedicated != self.business_id:
                    raise ValidationError('La instancia del agente está dedicada a otro negocio.')
            if guard_waba:
                lock_waba(self.waba_id)
                if embedded_signup_claim(self.business_id, self.waba_id, {self.phone_number_id}) is not None:
                    raise ValidationError('La WABA o el número están vinculados por otro comercio.')
                # YC-1: exclusión mutua con conexiones YCloud dedicadas (la
                # garantía es el trigger diferido de 0024; esto da un error claro).
                if ycloud_exclusivity_conflict(
                    self.waba_id, {self.phone_number_id}, provider=self.provider, exclude_channel=self.pk,
                ) is not None:
                    raise ValidationError('La WABA o el número están en uso por una conexión YCloud.')
            super().save(*args, **kwargs)


class Lead(models.Model):
    """Lead CRM: pertenece a MiRubro y lo gestionan humanos.

    El sync del agente solo lo crea con defaults; después nunca toca
    status/outcome/assigned_to/customer/appointment/acknowledged_*. Única
    excepción: `needs_attention_at` cuando el agente pide atención. Los datos
    informados por el bot viven en `LeadAgentState`.

    Atención humana (LEADS 04B.1):
    - `needs_attention_at` (lo escribe solo el receiver): cuándo el agente pidió
      atención por primera vez desde el último reconocimiento. Nunca lo borra
      ni lo edita un humano.
    - `acknowledged_at`/`acknowledged_by` (los escribe solo la acción humana
      de reconocer): cuándo y quién atendió ese pedido.
    - Pendiente ⇔ `needs_attention_at` informado, Lead no cerrado y sin
      reconocimiento posterior (`acknowledged_at < needs_attention_at`). Un
      pedido nuevo del agente después de un reconocimiento mueve
      `needs_attention_at` hacia adelante y lo vuelve pendiente sin tocar los
      datos humanos.

    `assigned_to` debe ser una membership activa del Business: se valida en
    el service/serializer futuro, no acá.
    """

    class Source(models.TextChoices):
        WHATSAPP_AGENT = 'whatsapp_agent', 'Agente de WhatsApp'

    class Status(models.TextChoices):
        NEW = 'new', 'Nuevo'
        IN_PROGRESS = 'in_progress', 'En gestión'
        CLOSED = 'closed', 'Cerrado'

    class Outcome(models.TextChoices):
        BOOKED = 'booked', 'Turno agendado'
        LINKED_CUSTOMER = 'linked_customer', 'Cliente identificado'
        NOT_INTERESTED = 'not_interested', 'No interesado'
        UNREACHABLE = 'unreachable', 'Sin respuesta'
        DUPLICATE = 'duplicate', 'Duplicado'
        SPAM = 'spam', 'Spam'
        OTHER = 'other', 'Otro'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='leads', on_delete=models.CASCADE)
    source = models.CharField(max_length=32, choices=Source.choices, default=Source.WHATSAPP_AGENT)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.NEW)
    outcome = models.CharField(max_length=32, choices=Outcome.choices, null=True, blank=True)
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='assigned_leads', on_delete=models.SET_NULL, null=True, blank=True,
    )
    customer = models.ForeignKey(
        'customers.Customer', related_name='leads', on_delete=models.SET_NULL, null=True, blank=True,
    )
    appointment = models.ForeignKey(
        'appointments.Appointment', related_name='leads', on_delete=models.SET_NULL, null=True, blank=True,
    )
    needs_attention_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='closed_leads', on_delete=models.SET_NULL, null=True, blank=True,
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='acknowledged_leads', on_delete=models.SET_NULL, null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['business', 'status', '-created_at'], name='lead_business_status_idx'),
        ]
        constraints = [
            models.CheckConstraint(check=Q(source__in=['whatsapp_agent']), name='lead_source_valid'),
            models.CheckConstraint(check=Q(status__in=['new', 'in_progress', 'closed']), name='lead_status_valid'),
            models.CheckConstraint(
                check=Q(outcome__isnull=True) | Q(outcome__in=[
                    'booked', 'linked_customer', 'not_interested', 'unreachable', 'duplicate', 'spam', 'other',
                ]),
                name='lead_outcome_valid',
            ),
            # outcome obligatorio al cerrar y nulo mientras no esté cerrado.
            models.CheckConstraint(
                check=(Q(status='closed') & Q(outcome__isnull=False)) | (~Q(status='closed') & Q(outcome__isnull=True)),
                name='lead_outcome_iff_closed',
            ),
            # Solo se reconoce un pedido de atención que existió.
            models.CheckConstraint(
                check=Q(acknowledged_at__isnull=True) | Q(needs_attention_at__isnull=False),
                name='lead_ack_requires_attention',
            ),
        ]

    @staticmethod
    def attention_pending_q() -> Q:
        """Filtro de Leads con atención pendiente (misma regla que `attention_pending`)."""
        return (
            Q(needs_attention_at__isnull=False)
            & ~Q(status=Lead.Status.CLOSED)
            & (Q(acknowledged_at__isnull=True) | Q(acknowledged_at__lt=F('needs_attention_at')))
        )

    @property
    def attention_acknowledged(self) -> bool:
        """El último pedido de atención ya fue reconocido por un humano."""
        return (
            self.needs_attention_at is not None
            and self.acknowledged_at is not None
            and self.acknowledged_at >= self.needs_attention_at
        )

    @property
    def attention_pending(self) -> bool:
        return (
            self.needs_attention_at is not None
            and self.status != Lead.Status.CLOSED
            and not self.attention_acknowledged
        )

    def save(self, *args, **kwargs):
        # Tenant safety (patrón CustomerNote): customer/appointment del mismo Business.
        if self.customer_id is not None and self.customer.business_id != self.business_id:
            raise ValueError('Lead.customer must belong to lead.business.')
        if self.appointment_id is not None and self.appointment.business_id != self.business_id:
            raise ValueError('Lead.appointment must belong to lead.business.')
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'Lead {self.pk} ({self.status})'


class LeadAgentState(models.Model):
    """Réplica de lo que informó el agente para un Lead (solo la escribe el sync).

    Identidad externa única por `(agent_instance, external_lead_id)`. No se
    guarda el payload crudo ni headers. Los mensajes de la conversación SÍ se
    guardan, pero aparte: ver `LeadAgentMessage` (LEADS 05C, a pedido explícito
    para el historial del detalle del Lead).
    """

    PATIENT_NAME_MAX_LENGTH = 150
    REASON_MAX_LENGTH = 500
    SUMMARY_MAX_LENGTH = 2000

    class AgentStatus(models.TextChoices):
        ACTIVE = 'active', 'Activa'
        CLOSED = 'closed', 'Cerrada'

    class CloseReason(models.TextChoices):
        IDLE = 'idle', 'Inactividad'
        RECEPTION = 'reception', 'Derivada a recepción'

    lead = models.OneToOneField(Lead, related_name='agent_state', on_delete=models.CASCADE, primary_key=True)

    # Identidad
    agent_instance = models.ForeignKey(AgentInstance, related_name='lead_states', on_delete=models.PROTECT)
    # RESTRICT (no PROTECT): borrar el Business borra canal y leads en la misma cascada.
    channel = models.ForeignKey(AgentChannel, related_name='lead_states', on_delete=models.RESTRICT)
    external_lead_id = models.UUIDField()
    external_conversation_id = models.CharField(max_length=64, db_index=True)
    previous_external_lead_id = models.UUIDField(null=True, blank=True)

    # Snapshot informado por el agente
    patient_name = models.CharField(max_length=PATIENT_NAME_MAX_LENGTH, null=True, blank=True)
    whatsapp_profile_name = models.CharField(max_length=PATIENT_NAME_MAX_LENGTH, null=True, blank=True)
    phone_e164 = models.CharField(
        max_length=16, validators=[RegexValidator(E164_REGEX, 'phone_e164 inválido (formato E.164).')],
    )
    reason = models.CharField(max_length=REASON_MAX_LENGTH, null=True, blank=True)
    preferred_time = models.CharField(max_length=REASON_MAX_LENGTH, null=True, blank=True)
    urgency = models.BooleanField(default=False)
    agent_status = models.CharField(max_length=16, choices=AgentStatus.choices, default=AgentStatus.ACTIVE)
    handoff_requested = models.BooleanField(default=False)
    handoff_requested_at = models.DateTimeField(null=True, blank=True)
    handoff_reasons = models.JSONField(default=list, blank=True)
    summary = models.CharField(max_length=SUMMARY_MAX_LENGTH, null=True, blank=True)

    # Timestamps del agente
    opened_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    close_reason = models.CharField(max_length=16, choices=CloseReason.choices, null=True, blank=True)
    last_message_at = models.DateTimeField()
    # Derivación a recepción: cuándo el bot se pausó a sí mismo entregando
    # ESTE lead a recepción (lead.sync `handoff_paused_at`, aditivo). Lo
    # informa el agente; MiRubro lo usa para mostrar "pendiente de
    # recepción · bot pausado" hasta un release posterior.
    handoff_paused_at = models.DateTimeField(null=True, blank=True)

    # Metadata de sync
    applied_version = models.PositiveBigIntegerField()
    payload_hash = models.CharField(max_length=64, blank=True, default='')
    last_event_id = models.UUIDField()
    last_synced_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['agent_instance', 'external_lead_id'], name='lead_agent_state_external_identity_unique'),
            models.CheckConstraint(check=Q(applied_version__gt=0), name='lead_agent_state_version_positive'),
            models.CheckConstraint(
                check=Q(payload_hash='') | Q(payload_hash__regex=PAYLOAD_HASH_REGEX), name='lead_agent_state_payload_hash_format',
            ),
            models.CheckConstraint(check=Q(phone_e164__regex=E164_REGEX), name='lead_agent_state_phone_e164_format'),
            models.CheckConstraint(check=Q(agent_status__in=['active', 'closed']), name='lead_agent_state_agent_status_valid'),
            models.CheckConstraint(
                check=Q(close_reason__isnull=True) | Q(close_reason__in=['idle', 'reception']),
                name='lead_agent_state_close_reason_valid',
            ),
            # Sin handoff no hay motivos de handoff.
            models.CheckConstraint(
                check=Q(handoff_requested=True) | Q(handoff_reasons=[]), name='lead_agent_state_reasons_require_handoff',
            ),
        ]

    def save(self, *args, **kwargs):
        # Invariantes cross-table (ver docstring del módulo): el receiver
        # service de 02B debe garantizarlas; esto es la última barrera.
        if self.channel.business_id != self.lead.business_id:
            raise ValueError('LeadAgentState.channel.business must match lead.business.')
        if self.channel.agent_instance_id != self.agent_instance_id:
            raise ValueError('LeadAgentState.channel.agent_instance must match agent_instance.')
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        # Sin PII (nombre/teléfono): solo identificadores.
        return f'LeadAgentState {self.lead_id} v{self.applied_version}'


class LeadAgentMessage(models.Model):
    """Mensaje de la conversación de WhatsApp de un Lead, replicado por el agente (LEADS 05C).

    El agente manda la ventana de mensajes del episodio del lead
    (openedAt..closedAt) en cada `lead.sync`; acá se guardan por
    `(lead, external_message_id)`, lo que hace reintentos y reenvíos
    idempotentes (upsert, nunca duplica). Solo lectura humana (CRM); no hay
    endpoint de escritura humana. `sender` distingue paciente / bot / staff
    (recepción, mensaje humano enviado por takeover) incluso cuando
    `role=assistant` cubre a los dos últimos.
    """

    TEXT_MAX_LENGTH = 4000

    class Role(models.TextChoices):
        USER = 'user', 'Paciente'
        ASSISTANT = 'assistant', 'Agente'

    class Sender(models.TextChoices):
        PATIENT = 'patient', 'Paciente'
        BOT = 'bot', 'Bot'
        STAFF = 'staff', 'Recepción'

    class Status(models.TextChoices):
        SENT = 'sent', 'Enviado'
        DELIVERED = 'delivered', 'Entregado'
        READ = 'read', 'Leído'
        FAILED = 'failed', 'Fallido'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(Lead, related_name='agent_messages', on_delete=models.CASCADE)
    external_message_id = models.CharField(max_length=64)
    role = models.CharField(max_length=16, choices=Role.choices)
    sender = models.CharField(max_length=16, choices=Sender.choices)
    text = models.CharField(max_length=TEXT_MAX_LENGTH)
    sent_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sent_at', 'id']
        constraints = [
            models.UniqueConstraint(fields=['lead', 'external_message_id'], name='lead_agent_message_unique'),
            models.CheckConstraint(check=Q(role__in=['user', 'assistant']), name='lead_agent_message_role_valid'),
            models.CheckConstraint(check=Q(sender__in=['patient', 'bot', 'staff']), name='lead_agent_message_sender_valid'),
            models.CheckConstraint(
                check=Q(status__isnull=True) | Q(status__in=['sent', 'delivered', 'read', 'failed']),
                name='lead_agent_message_status_valid',
            ),
            models.CheckConstraint(check=~Q(text=''), name='lead_agent_message_text_not_empty'),
        ]
        indexes = [
            models.Index(fields=['lead', 'sent_at'], name='lead_agent_message_lead_idx'),
        ]

    def __str__(self) -> str:
        return f'LeadAgentMessage {self.pk} lead={self.lead_id} ({self.role})'


class LeadNote(models.Model):
    """Nota interna del equipo sobre un Lead (mismo patrón que `CustomerNote`).

    `business` se denormaliza y `save()` garantiza que coincide con el del Lead.
    """

    BODY_MAX_LENGTH = 2000

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='lead_notes', on_delete=models.CASCADE)
    lead = models.ForeignKey(Lead, related_name='notes', on_delete=models.CASCADE)
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='lead_notes', on_delete=models.SET_NULL, null=True, blank=True,
    )
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['business', 'lead', '-created_at'], name='lead_note_feed_idx'),
        ]
        constraints = [
            models.CheckConstraint(check=~Q(body=''), name='lead_note_body_not_empty'),
        ]

    def save(self, *args, **kwargs):
        if self.lead_id is not None:
            lead_business_id = self.lead.business_id
            if self.business_id is None:
                self.business_id = lead_business_id
            elif self.business_id != lead_business_id:
                raise ValueError('LeadNote.business must match lead.business.')
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'LeadNote {self.pk} ({self.lead_id})'


class LeadActivity(models.Model):
    """Historial humano/operativo de un Lead (LEADS 04B.4). Append-only.

    Mismo patrón que `sales.OrderHistory` (una fila por evento, actor FK,
    valores anterior/nuevo) con `business` denormalizado como `LeadNote`.
    Solo lo escriben las acciones humanas de la API CRM, dentro de la misma
    transacción que el cambio: el sync del agente (`LeadAgentState`,
    `needs_attention_at`, duplicate/stale) nunca genera actividad.

    Granularidad: un evento por cambio semántico. Un PATCH con varios cambios
    genera varios eventos con el mismo `created_at` y `position` (orden fijo
    dentro del PATCH). Cerrar es un único evento `closed` (con el `outcome` en
    `metadata`), no `status_changed` + `outcome_changed`.

    `previous_value`/`new_value` guardan solo identificadores crudos (status,
    outcome, user id, UUID de Customer/Appointment); las etiquetas se resuelven
    al leer, así no se duplica PII del cliente en el historial.
    """

    class Kind(models.TextChoices):
        STATUS_CHANGED = 'status_changed', 'Cambio de estado'
        CLOSED = 'closed', 'Lead cerrado'
        OUTCOME_CHANGED = 'outcome_changed', 'Cambio de resultado'
        ASSIGNED = 'assigned', 'Asignado'
        REASSIGNED = 'reassigned', 'Reasignado'
        UNASSIGNED = 'unassigned', 'Desasignado'
        CUSTOMER_LINKED = 'customer_linked', 'Cliente vinculado'
        CUSTOMER_CHANGED = 'customer_changed', 'Cliente cambiado'
        CUSTOMER_UNLINKED = 'customer_unlinked', 'Cliente desvinculado'
        APPOINTMENT_LINKED = 'appointment_linked', 'Turno vinculado'
        APPOINTMENT_CHANGED = 'appointment_changed', 'Turno cambiado'
        APPOINTMENT_UNLINKED = 'appointment_unlinked', 'Turno desvinculado'
        ATTENTION_ACKNOWLEDGED = 'attention_acknowledged', 'Atención reconocida'
        # MIRUBRO TAKEOVER 05A: control humano de la conversación. Se registra
        # en el Lead desde el que se pidió el comando.
        TAKEOVER_REQUESTED = 'takeover_requested', 'Toma de conversación solicitada'
        TAKEOVER_APPLIED = 'takeover_applied', 'Conversación tomada (bot pausado)'
        TAKEOVER_FAILED = 'takeover_failed', 'Falló la toma de conversación'
        RELEASE_REQUESTED = 'release_requested', 'Reanudación del bot solicitada'
        RELEASE_APPLIED = 'release_applied', 'Bot reanudado'
        RELEASE_FAILED = 'release_failed', 'Falló la reanudación del bot'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='lead_activities', on_delete=models.CASCADE)
    lead = models.ForeignKey(Lead, related_name='activities', on_delete=models.CASCADE)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='lead_activities', on_delete=models.SET_NULL, null=True, blank=True,
    )
    previous_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField()

    class Meta:
        # Más reciente primero; dentro de un mismo PATCH, en el orden canónico.
        ordering = ['-created_at', 'position']
        indexes = [
            models.Index(fields=['business', 'lead', '-created_at'], name='lead_activity_feed_idx'),
        ]
        constraints = [
            models.CheckConstraint(
                check=Q(kind__in=[
                    'status_changed', 'closed', 'outcome_changed', 'assigned', 'reassigned', 'unassigned',
                    'customer_linked', 'customer_changed', 'customer_unlinked', 'appointment_linked',
                    'appointment_changed', 'appointment_unlinked', 'attention_acknowledged',
                    'takeover_requested', 'takeover_applied', 'takeover_failed',
                    'release_requested', 'release_applied', 'release_failed',
                ]),
                name='lead_activity_kind_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.lead_id is not None:
            lead_business_id = self.lead.business_id
            if self.business_id is None:
                self.business_id = lead_business_id
            elif self.business_id != lead_business_id:
                raise ValueError('LeadActivity.business must match lead.business.')
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f'LeadActivity {self.kind} ({self.lead_id})'


# ── MIRUBRO TAKEOVER 05A — control humano de la conversación ─────────────────

# Id opaco de la Conversation del agente (Contract V1 §3). El agente resuelve
# los comandos SOLO por este valor; cualquier otro formato le da 404.
EXTERNAL_CONVERSATION_ID_REGEX = r'^wac1_[0-9a-f]{32}$'


class ConversationControl(models.Model):
    """Estado deseado/operativo de la pausa del bot para UNA conversación.

    La pausa es de la Conversation del agente, no del episodio Lead: varios
    Leads (p. ej. uno nuevo tras 72 h) comparten `external_conversation_id` y
    leen esta misma fila. Identidad: `(business, external_conversation_id)`.

    `state` refleja lo que MiRubro SABE, no lo que pidió: `taken` solo después
    del ACK 2xx del agente para el comando vigente. Los comandos viven en
    `TakeoverCommand` (outbox con reintentos); `command_version` es la versión
    del último comando creado (monotónica, nunca se reutiliza).
    """

    class State(models.TextChoices):
        ACTIVE = 'active', 'Bot activo'
        TAKEOVER_PENDING = 'takeover_pending', 'Tomando conversación'
        TAKEN = 'taken', 'Conversación tomada'
        RELEASE_PENDING = 'release_pending', 'Reanudando bot'
        ERROR = 'error', 'Error'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='conversation_controls', on_delete=models.CASCADE)
    external_conversation_id = models.CharField(
        max_length=64,
        validators=[RegexValidator(EXTERNAL_CONVERSATION_ID_REGEX, 'external_conversation_id inválido.')],
    )
    state = models.CharField(max_length=24, choices=State.choices, default=State.ACTIVE)
    command_version = models.PositiveBigIntegerField(default=0)
    last_command_action = models.CharField(max_length=16, null=True, blank=True)
    last_event_id = models.UUIDField(null=True, blank=True)
    # Mayor `applied_version` informada por el agente (cualquier respuesta 2xx).
    # Si supera `command_version`, MiRubro perdió estado: el próximo comando
    # sale con una versión mayor a ambas (nunca se intenta bajar la del agente).
    agent_applied_version = models.PositiveBigIntegerField(default=0)
    taken_at = models.DateTimeField(null=True, blank=True)
    taken_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='taken_conversations', on_delete=models.SET_NULL, null=True, blank=True,
    )
    released_at = models.DateTimeField(null=True, blank=True)
    last_command_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=48, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['business', 'external_conversation_id'], name='conversation_control_identity_unique',
            ),
            models.CheckConstraint(
                check=Q(external_conversation_id__regex=EXTERNAL_CONVERSATION_ID_REGEX),
                name='conversation_control_external_id_format',
            ),
            models.CheckConstraint(
                check=Q(state__in=['active', 'takeover_pending', 'taken', 'release_pending', 'error']),
                name='conversation_control_state_valid',
            ),
            models.CheckConstraint(
                check=Q(last_command_action__isnull=True) | Q(last_command_action__in=['takeover', 'release']),
                name='conversation_control_last_action_valid',
            ),
            # Sin comandos: estado activo y sin event_id/acción.
            models.CheckConstraint(
                check=(
                    Q(command_version=0, state='active', last_event_id__isnull=True, last_command_action__isnull=True)
                    | Q(command_version__gt=0, last_event_id__isnull=False, last_command_action__isnull=False)
                ),
                name='conversation_control_version_coherent',
            ),
            models.CheckConstraint(
                check=~Q(state='taken') | Q(taken_at__isnull=False), name='conversation_control_taken_has_taken_at',
            ),
        ]

    def __str__(self) -> str:
        return f'ConversationControl {self.external_conversation_id} ({self.state} v{self.command_version})'


class TakeoverCommand(models.Model):
    """Un comando humano takeover/release hacia el agente (outbox durable).

    Se crea en la misma transacción que mueve `ConversationControl` a
    `*_pending`; el HTTP sale después del commit. Los reintentos reusan
    `version`, `event_id` y `occurred_at` (mismo body); solo cambian
    request_id/timestamp/firma. No guarda payload crudo, headers ni PII.
    """

    class Action(models.TextChoices):
        TAKEOVER = 'takeover', 'Tomar conversación'
        RELEASE = 'release', 'Reanudar bot'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendiente'
        DELIVERING = 'delivering', 'Enviando'
        DELIVERED = 'delivered', 'Entregado'
        FAILED = 'failed', 'Fallido'

    class Result(models.TextChoices):
        APPLIED = 'applied', 'Aplicado'
        DUPLICATE = 'duplicate', 'Duplicado'
        STALE = 'stale', 'Obsoleto'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation_control = models.ForeignKey(ConversationControl, related_name='commands', on_delete=models.CASCADE)
    version = models.PositiveBigIntegerField()
    event_id = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    action = models.CharField(max_length=16, choices=Action.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    result = models.CharField(max_length=16, choices=Result.choices, null=True, blank=True)
    occurred_at = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_status = models.PositiveSmallIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=48, null=True, blank=True)
    agent_applied_version = models.PositiveBigIntegerField(null=True, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='takeover_commands', on_delete=models.SET_NULL, null=True, blank=True,
    )
    # Lead desde el que se pidió (para el historial); la conversación puede abarcar varios.
    requested_from_lead = models.ForeignKey(
        Lead, related_name='takeover_commands', on_delete=models.SET_NULL, null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-version']
        indexes = [
            models.Index(fields=['status', 'next_attempt_at'], name='takeover_command_due_idx'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['conversation_control', 'version'], name='takeover_command_version_unique'),
            models.CheckConstraint(check=Q(version__gt=0), name='takeover_command_version_positive'),
            models.CheckConstraint(check=Q(action__in=['takeover', 'release']), name='takeover_command_action_valid'),
            models.CheckConstraint(
                check=Q(status__in=['pending', 'delivering', 'delivered', 'failed']), name='takeover_command_status_valid',
            ),
            models.CheckConstraint(
                check=Q(result__isnull=True) | Q(result__in=['applied', 'duplicate', 'stale']),
                name='takeover_command_result_valid',
            ),
            # delivered ⇔ result + delivered_at.
            models.CheckConstraint(
                check=(Q(status='delivered') & Q(result__isnull=False) & Q(delivered_at__isnull=False))
                | (~Q(status='delivered') & Q(result__isnull=True) & Q(delivered_at__isnull=True)),
                name='takeover_command_delivered_coherent',
            ),
            models.CheckConstraint(
                check=~Q(status='pending') | Q(next_attempt_at__isnull=False), name='takeover_command_pending_scheduled',
            ),
            models.CheckConstraint(
                check=~Q(status='delivering') | Q(lease_until__isnull=False), name='takeover_command_delivering_leased',
            ),
            models.CheckConstraint(
                check=(Q(status='failed') & Q(failed_at__isnull=False)) | (~Q(status='failed') & Q(failed_at__isnull=True)),
                name='takeover_command_failed_coherent',
            ),
        ]

    def __str__(self) -> str:
        return f'TakeoverCommand {self.action} v{self.version} ({self.status})'


# ── MIRUBRO HUMAN MESSAGES — recepción responde al paciente por WhatsApp ────

class LeadStaffMessage(models.Model):
    """Outbox durable de un mensaje escrito por recepción hacia el paciente.

    Mismo patrón que `TakeoverCommand`: outbox con reintentos (skip-locked,
    attempts, lease, backoff). El agente no tiene canal de feedback propio
    para este envío (su respuesta solo dice `queued`/`duplicate`, nunca
    `delivered`/`read`): acá solo se registra si LLEGÓ A ENCOLARSE en el
    agente (`status=delivered` + `result` + `message_id`), nunca si el
    WhatsApp del paciente la recibió. El estado real de entrega llega
    después, solo, vía `lead.sync` → `LeadAgentMessage` (`message_id` de la
    respuesta == `external_message_id` sincronizado; ver
    `services.human_messages.authored_by_map`).

    `client_message_id`/`event_id` se generan una vez al encolar y se
    reutilizan en todos los reintentos HTTP (mismo body, misma identidad
    lógica del mensaje para el agente).
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendiente'
        DELIVERING = 'delivering', 'Enviando'
        DELIVERED = 'delivered', 'Encolado en el agente'
        FAILED = 'failed', 'Fallido'

    class Result(models.TextChoices):
        QUEUED = 'queued', 'Encolado'
        DUPLICATE = 'duplicate', 'Duplicado'

    TEXT_MAX_LENGTH = 4096

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lead = models.ForeignKey(Lead, related_name='staff_messages', on_delete=models.CASCADE)
    client_message_id = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    event_id = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    text = models.CharField(max_length=TEXT_MAX_LENGTH)
    occurred_at = models.DateTimeField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='lead_staff_messages', on_delete=models.SET_NULL, null=True, blank=True,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    result = models.CharField(max_length=16, choices=Result.choices, null=True, blank=True)
    # `message_id` del agente (contrato MIRUBRO_HUMAN_MESSAGES): nunca es un UUID propio de MiRubro.
    message_id = models.CharField(max_length=64, null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_status = models.PositiveSmallIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=48, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    # PROD-14 PR 3.1: conexión autorizada (`whatsapp_authorizations.connection_ref`)
    # del canal del lead al escribir el mensaje. Solo sale por esa misma
    # conexión: tras una desconexión o reconexión falla (`connection_changed`).
    # Null = mensaje anterior a 3.1 o canal sin autorización.
    connection_ref = models.CharField(max_length=80, null=True, blank=True, editable=False)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['status', 'next_attempt_at'], name='lead_staff_message_due_idx'),
            models.Index(fields=['lead', 'created_at'], name='lead_staff_message_lead_idx'),
        ]
        constraints = [
            models.CheckConstraint(check=~Q(text=''), name='lead_staff_message_text_not_empty'),
            models.CheckConstraint(
                check=Q(status__in=['pending', 'delivering', 'delivered', 'failed']),
                name='lead_staff_message_status_valid',
            ),
            models.CheckConstraint(
                check=Q(result__isnull=True) | Q(result__in=['queued', 'duplicate']),
                name='lead_staff_message_result_valid',
            ),
            # delivered ⇔ result + delivered_at + message_id (el agente siempre lo informa en 2xx).
            models.CheckConstraint(
                check=(
                    Q(status='delivered') & Q(result__isnull=False) & Q(delivered_at__isnull=False)
                    & Q(message_id__isnull=False)
                )
                | (~Q(status='delivered') & Q(result__isnull=True) & Q(delivered_at__isnull=True)),
                name='lead_staff_message_delivered_coherent',
            ),
            models.CheckConstraint(
                check=~Q(status='pending') | Q(next_attempt_at__isnull=False), name='lead_staff_message_pending_scheduled',
            ),
            models.CheckConstraint(
                check=~Q(status='delivering') | Q(lease_until__isnull=False), name='lead_staff_message_delivering_leased',
            ),
            models.CheckConstraint(
                check=(Q(status='failed') & Q(failed_at__isnull=False)) | (~Q(status='failed') & Q(failed_at__isnull=True)),
                name='lead_staff_message_failed_coherent',
            ),
        ]

    def __str__(self) -> str:
        return f'LeadStaffMessage {self.pk} lead={self.lead_id} ({self.status})'


# ── SLICE 3A — propuesta estructurada de turno desde recepción ───────────────

class AppointmentProposal(models.Model):
    """Turno ofrecido por recepción a un Lead por WhatsApp (Slice 3A).

    NO es un `Appointment`: no reserva el slot, no crea hold ni pago. La
    disponibilidad se valida al crearla y deberá revalidarse al confirmar.
    Los snapshots (`service_*`, `professional_name`, `deposit_*`, `currency`)
    son la representación histórica de lo ofrecido; `service`/`professional`
    quedan con PROTECT para no perder la referencia en silencio.

    El mensaje al paciente sale por el outbox `LeadStaffMessage`
    (`staff_message`); su resultado sincroniza `status`
    (`services.human_messages._record_response`): `pending_delivery` → `queued`
    (encolado en el agente, NO entregado por WhatsApp) | `delivery_failed`.
    `expires_at` arranca al pasar a `queued`; la expiración es lazy
    (`services.appointment_proposals`).

    Idempotencia: `(business, idempotency_key)` única; el payload pedido se
    compara contra `lead`/`service`/`professional`/`proposed_start_at`, que se
    guardan tal cual se pidieron (el backend no los reinterpreta).
    """

    class Status(models.TextChoices):
        PENDING_DELIVERY = 'pending_delivery', 'Enviando'
        QUEUED = 'queued', 'Enviada'
        DELIVERY_FAILED = 'delivery_failed', 'Falló el envío'
        EXPIRED = 'expired', 'Vencida'
        SUPERSEDED = 'superseded', 'Reemplazada'
        CONVERTED = 'converted', 'Convertida'

    ACTIVE_STATUSES = (Status.PENDING_DELIVERY, Status.QUEUED)
    QUEUED_TTL = dt.timedelta(hours=24)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='appointment_proposals', on_delete=models.CASCADE)
    lead = models.ForeignKey(Lead, related_name='appointment_proposals', on_delete=models.CASCADE)
    service = models.ForeignKey(
        'appointments.AppointmentService', related_name='lead_proposals', on_delete=models.PROTECT,
    )
    professional = models.ForeignKey(
        'appointments.AppointmentProfessional', related_name='lead_proposals', on_delete=models.PROTECT,
        null=True, blank=True,
    )
    proposed_start_at = models.DateTimeField()
    proposed_end_at = models.DateTimeField()

    service_name = models.CharField(max_length=255)
    professional_name = models.CharField(max_length=255, null=True, blank=True)
    service_duration_minutes = models.PositiveIntegerField()
    service_price = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3)
    deposit_type = models.CharField(max_length=16)
    deposit_value = models.DecimalField(max_digits=12, decimal_places=2)
    deposit_amount = models.DecimalField(max_digits=12, decimal_places=2)

    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING_DELIVERY)
    expires_at = models.DateTimeField(null=True, blank=True)
    idempotency_key = models.UUIDField()
    staff_message = models.OneToOneField(
        LeadStaffMessage, related_name='appointment_proposal', on_delete=models.PROTECT, null=True, blank=True,
    )
    confirmation_requested_at = models.DateTimeField(null=True, blank=True)
    confirmation_message_id = models.CharField(max_length=64, null=True, blank=True)
    # Solo la conversión manual vincula un turno real y marca `converted`.
    appointment = models.OneToOneField(
        'appointments.Appointment', related_name='lead_proposal', on_delete=models.SET_NULL, null=True, blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='appointment_proposals', on_delete=models.SET_NULL,
        null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['business', 'lead', '-created_at'], name='appt_proposal_lead_idx'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['business', 'idempotency_key'], name='appt_proposal_idempotency_unique'),
            models.UniqueConstraint(
                fields=['business', 'lead'], condition=Q(status__in=['pending_delivery', 'queued']),
                name='appt_proposal_one_active_per_lead',
            ),
            models.CheckConstraint(
                check=Q(proposed_start_at__lt=F('proposed_end_at')), name='appt_proposal_range_valid',
            ),
            models.CheckConstraint(check=Q(service_duration_minutes__gt=0), name='appt_proposal_duration_positive'),
            models.CheckConstraint(check=Q(service_price__gte=0), name='appt_proposal_price_non_negative'),
            models.CheckConstraint(check=Q(deposit_value__gte=0), name='appt_proposal_deposit_value_non_negative'),
            models.CheckConstraint(check=Q(deposit_amount__gte=0), name='appt_proposal_deposit_amount_non_negative'),
            models.CheckConstraint(
                check=Q(deposit_type__in=['none', 'fixed', 'percentage']), name='appt_proposal_deposit_type_valid',
            ),
            models.CheckConstraint(
                check=Q(status__in=['pending_delivery', 'queued', 'delivery_failed', 'expired', 'superseded', 'converted']),
                name='appt_proposal_status_valid',
            ),
            # La ventana de 24 h existe solo desde que el agente aceptó el mensaje.
            models.CheckConstraint(
                check=~Q(status='queued') | Q(expires_at__isnull=False), name='appt_proposal_queued_expires',
            ),
        ]

    def __str__(self) -> str:
        return f'AppointmentProposal {self.pk} lead={self.lead_id} ({self.status})'


# ── PROD-02E4A: telemetría operativa de IA ────────────────────────────────────
#
# Una fila por intento REAL contra el proveedor de IA, informado por el agente.
# Es consumo operativo, separado del comercial (AppointmentAIUsageSession /
# Charge / Authorization): nunca crea sesiones, cargos ni concede acceso.
# El tenant sale del AgentChannel de la instancia autenticada que estaba
# activo en `executed_at` (nunca de un business_id del agente).
# NULL en una métrica = desconocida; 0 = realmente cero.
# Sin prompts, respuestas, mensajes, nombres, teléfonos ni payloads.

AI_TELEMETRY_PROVIDERS = ('openai',)
AI_TELEMETRY_OPERATIONS = ('response', 'chat_completion', 'embedding', 'transcription', 'moderation')
AI_TELEMETRY_ERROR_CODES = (
    'timeout', 'rate_limited', 'provider_unavailable', 'invalid_request', 'authentication',
    'content_filtered', 'context_length_exceeded', 'network', 'cancelled', 'unknown',
)
AI_TELEMETRY_MODEL_REGEX = r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$'
AI_TELEMETRY_PROVIDER_REQUEST_ID_REGEX = r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
AI_TELEMETRY_MAX_TOKENS = 10_000_000
AI_TELEMETRY_MAX_LATENCY_MS = 3_600_000


class AgentAIExecution(models.Model):

    class Status(models.TextChoices):
        SUCCEEDED = 'succeeded', 'Exitosa'
        FAILED = 'failed', 'Fallida'
        UNKNOWN = 'unknown', 'Resultado desconocido'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Identidad externa inmutable, única por instancia emisora.
    event_id = models.UUIDField()
    business = models.ForeignKey('business.Business', related_name='agent_ai_executions', on_delete=models.PROTECT)
    agent_instance = models.ForeignKey(AgentInstance, related_name='ai_executions', on_delete=models.PROTECT)
    channel = models.ForeignKey(AgentChannel, related_name='ai_executions', on_delete=models.PROTECT)
    interaction_id = models.UUIDField(null=True, blank=True)
    # Vínculo opcional con la autorización comercial de esa interacción (mismo Business).
    authorization = models.ForeignKey(
        'appointments.AppointmentAIUsageAuthorization', related_name='ai_executions',
        on_delete=models.PROTECT, null=True, blank=True,
    )
    provider = models.CharField(max_length=32, choices=[(p, p) for p in AI_TELEMETRY_PROVIDERS])
    model = models.CharField(max_length=64)
    operation = models.CharField(max_length=32, choices=[(o, o) for o in AI_TELEMETRY_OPERATIONS])
    status = models.CharField(max_length=16, choices=Status.choices)
    error_code = models.CharField(
        max_length=32, choices=[(c, c) for c in AI_TELEMETRY_ERROR_CODES], null=True, blank=True,
    )
    input_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    output_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    cached_input_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    provider_request_id = models.CharField(max_length=128, null=True, blank=True)
    latency_ms = models.PositiveIntegerField(null=True, blank=True)
    executed_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    # sha256 del evento normalizado: un replay con otro contenido es conflicto.
    payload_hash = models.CharField(max_length=64)
    request_id = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['agent_instance', 'event_id'], name='agent_ai_execution_event_unique'),
            models.CheckConstraint(check=Q(provider__in=list(AI_TELEMETRY_PROVIDERS)), name='agent_ai_execution_provider_valid'),
            models.CheckConstraint(check=Q(operation__in=list(AI_TELEMETRY_OPERATIONS)), name='agent_ai_execution_operation_valid'),
            models.CheckConstraint(check=Q(model__regex=AI_TELEMETRY_MODEL_REGEX), name='agent_ai_execution_model_format'),
            models.CheckConstraint(
                check=Q(provider_request_id__isnull=True)
                | Q(provider_request_id__regex=AI_TELEMETRY_PROVIDER_REQUEST_ID_REGEX),
                name='agent_ai_execution_provider_request_id_format',
            ),
            models.CheckConstraint(
                check=(Q(status='succeeded') & Q(error_code__isnull=True))
                | (Q(status='failed') & Q(error_code__in=list(AI_TELEMETRY_ERROR_CODES)))
                | (Q(status='unknown') & (Q(error_code__isnull=True) | Q(error_code__in=list(AI_TELEMETRY_ERROR_CODES)))),
                name='agent_ai_execution_status_error_coherent',
            ),
            models.CheckConstraint(
                check=(Q(input_tokens__isnull=True) | Q(input_tokens__lte=AI_TELEMETRY_MAX_TOKENS))
                & (Q(output_tokens__isnull=True) | Q(output_tokens__lte=AI_TELEMETRY_MAX_TOKENS))
                & (Q(latency_ms__isnull=True) | Q(latency_ms__lte=AI_TELEMETRY_MAX_LATENCY_MS)),
                name='agent_ai_execution_metrics_bounded',
            ),
            models.CheckConstraint(
                check=Q(cached_input_tokens__isnull=True)
                | (Q(input_tokens__isnull=False) & Q(cached_input_tokens__lte=F('input_tokens'))),
                name='agent_ai_execution_cached_within_input',
            ),
            models.CheckConstraint(
                check=Q(authorization__isnull=True) | Q(interaction_id__isnull=False),
                name='agent_ai_execution_authorization_needs_interaction',
            ),
            models.CheckConstraint(check=Q(payload_hash__regex=PAYLOAD_HASH_REGEX), name='agent_ai_execution_payload_hash_format'),
        ]
        indexes = [
            models.Index(fields=['business', 'executed_at'], name='agent_ai_exec_business_idx'),
            models.Index(fields=['business', 'interaction_id'], name='agent_ai_exec_interaction_idx'),
            models.Index(fields=['agent_instance', 'executed_at'], name='agent_ai_exec_instance_idx'),
        ]

    def save(self, *args, **kwargs):
        # Inmutable: el historial nunca se reescribe (ni por replay).
        if not self._state.adding:
            raise ValueError('AgentAIExecution is append-only.')
        if self.channel.business_id != self.business_id or self.channel.agent_instance_id != self.agent_instance_id:
            raise ValueError('Channel, instance and business must match.')
        if self.authorization_id is not None and (
            self.authorization.business_id != self.business_id
            or self.authorization.interaction_id != self.interaction_id
        ):
            raise ValueError('The authorization must be the same Business and interaction.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('AgentAIExecution is append-only.')

    def __str__(self) -> str:
        return f'AgentAIExecution {self.event_id} business={self.business_id} ({self.status})'


# ── PROD-02E4D: tarifas internas de proveedores de IA (costo ESTIMADO) ────────
#
# Versionadas por (provider, model) y vigencia [valid_from, valid_until).
# Solo las `verified` se usan para estimar; ninguna viene sembrada (no hay
# tarifas reales inventadas): sin una verificada vigente el costo es "no
# disponible". Nunca se editan importes de una versión: se cierra y se crea
# otra. Una vigencia superpuesta se rechaza al guardar y, si igual existiera
# (bulk/update), la estimación falla cerrada (`ambiguous_rate`).

class AIProviderRate(models.Model):

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Borrador (no se usa)'
        VERIFIED = 'verified', 'Verificada'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.CharField(max_length=32, choices=[(p, p) for p in AI_TELEMETRY_PROVIDERS])
    model = models.CharField(max_length=64)
    # USD por millón de tokens
    input_per_million = models.DecimalField(max_digits=14, decimal_places=6)
    cached_input_per_million = models.DecimalField(max_digits=14, decimal_places=6)
    output_per_million = models.DecimalField(max_digits=14, decimal_places=6)
    currency = models.CharField(max_length=3, default='USD', editable=False)
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    # De dónde sale el valor (URL/documento/fecha de consulta); obligatorio
    source_reference = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(check=Q(provider__in=list(AI_TELEMETRY_PROVIDERS)), name='ai_provider_rate_provider_valid'),
            models.CheckConstraint(check=Q(model__regex=AI_TELEMETRY_MODEL_REGEX), name='ai_provider_rate_model_format'),
            models.CheckConstraint(check=Q(currency='USD'), name='ai_provider_rate_currency_usd'),
            models.CheckConstraint(
                check=Q(input_per_million__gte=0) & Q(cached_input_per_million__gte=0) & Q(output_per_million__gte=0),
                name='ai_provider_rate_non_negative',
            ),
            models.CheckConstraint(
                check=Q(valid_until__isnull=True) | Q(valid_until__gt=F('valid_from')),
                name='ai_provider_rate_valid_window',
            ),
            models.CheckConstraint(check=~Q(source_reference=''), name='ai_provider_rate_source_required'),
            models.UniqueConstraint(fields=['provider', 'model', 'valid_from'], name='ai_provider_rate_version_unique'),
        ]
        indexes = [models.Index(fields=['provider', 'model', 'valid_from'], name='ai_provider_rate_lookup')]

    def __str__(self) -> str:
        return f'AIProviderRate {self.provider}/{self.model} from {self.valid_from:%Y-%m-%d} ({self.status})'

    def _overlapping(self):
        others = type(self).objects.filter(provider=self.provider, model=self.model).exclude(pk=self.pk)
        if self.valid_until is not None:
            others = others.filter(valid_from__lt=self.valid_until)
        return others.filter(Q(valid_until__isnull=True) | Q(valid_until__gt=self.valid_from))

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError

        if self._overlapping().exists():
            raise ValidationError('Overlapping validity for this provider and model.')
        if not self._state.adding:
            persisted = type(self).objects.get(pk=self.pk)
            amounts = ('provider', 'model', 'input_per_million', 'cached_input_per_million', 'output_per_million', 'valid_from')
            if any(getattr(persisted, f) != getattr(self, f) for f in amounts):
                raise ValidationError('Rate amounts are immutable; close this version and create a new one.')
        return super().save(*args, **kwargs)


# ── PROD-03A: configuración individual de Recepcionista IA ─────────────────

# Patrones de secretos que nunca deben quedar en texto editable (API keys,
# tokens de Meta, Fernet, claves privadas, headers Bearer). Barrera barata:
# las credenciales viven en AgentCredential (cifradas), nunca acá.
_SECRET_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r'\bsk-[A-Za-z0-9_-]{16,}',
        r'\bEAA[A-Za-z0-9]{24,}',
        r'\bgAAAAA[A-Za-z0-9_=-]{32,}',
        r'-----BEGIN [A-Z ]*PRIVATE KEY-----',
        r'\bBearer\s+[A-Za-z0-9._~+/=-]{16,}',
        r'\bAKIA[0-9A-Z]{16}\b',
    )
)

RECEPTIONIST_MAX_SERVICES = 30
RECEPTIONIST_MAX_FAQS = 30
# Por lista: claves admitidas con su largo máximo; la primera es obligatoria
# y es la identidad del elemento (no se repite, sin distinguir mayúsculas).
RECEPTIONIST_ITEM_LIMITS = {
    'services': {'name': 120, 'description': 500},
    'faqs': {'question': 300, 'answer': 1000},
}
# Mínimo para que el agente atienda sin inventar: identidad, rubro,
# descripción, bienvenida y al menos un servicio. Los horarios NO son
# obligatorios (PROD-03B): un negocio a demanda o sin horarios definidos no
# debe cargar datos ficticios; sin horarios el agente no los informa.
RECEPTIONIST_REQUIRED_FOR_READY = (
    'assistant_name', 'business_category', 'business_description', 'welcome_message',
)


def validate_receptionist_text(value: str) -> None:
    if '\x00' in value:
        raise ValidationError('El texto no puede contener caracteres nulos.')
    if any(pattern.search(value) for pattern in _SECRET_PATTERNS):
        raise ValidationError('El texto parece contener una credencial o secreto; no se guarda acá.')


def _validate_items(value, *, field: str, max_items: int) -> None:
    limits = RECEPTIONIST_ITEM_LIMITS[field]
    identity_key = next(iter(limits))
    if not isinstance(value, list):
        raise ValidationError('Debe ser una lista.')
    if len(value) > max_items:
        raise ValidationError(f'Máximo {max_items} elementos.')
    seen = set()
    for item in value:
        if not isinstance(item, dict) or not set(item) <= set(limits) or identity_key not in item:
            raise ValidationError(f'Cada elemento admite solo {sorted(limits)} y requiere "{identity_key}".')
        for key, max_length in limits.items():
            text = item.get(key, '')
            if not isinstance(text, str):
                raise ValidationError(f'"{key}" debe ser texto.')
            if len(text) > max_length:
                raise ValidationError(f'"{key}" admite hasta {max_length} caracteres.')
            validate_receptionist_text(text)
        if field == 'faqs' and not item.get('answer', '').strip():
            raise ValidationError('Cada pregunta frecuente requiere una respuesta.')
        identity = item[identity_key].strip().casefold()
        if not identity:
            raise ValidationError(f'"{identity_key}" no puede estar vacío.')
        if identity in seen:
            raise ValidationError(f'"{item[identity_key].strip()}" está repetido.')
        seen.add(identity)


def validate_receptionist_services(value) -> None:
    _validate_items(value, field='services', max_items=RECEPTIONIST_MAX_SERVICES)


def validate_receptionist_faqs(value) -> None:
    _validate_items(value, field='faqs', max_items=RECEPTIONIST_MAX_FAQS)


class ReceptionistConfig(models.Model):
    """Configuración individual de la Recepcionista IA de un Business.

    Una por Business: es el agente lógico del negocio. El deployment que la
    atiende NO se guarda acá; sale del `AgentChannel` activo del Business,
    única fuente de la relación agente ↔ negocio (una `AgentInstance` puede
    atender varios negocios). Ver `services/receptionist_config.py`.

    Solo contenido editable del negocio. Fuera de este modelo, por diseño:
    - Datos que ya existen del Business (nombre, dirección, teléfono, zona
      horaria): se leen de `Business`/`BusinessBillingProfile`/`BusinessBranding`.
    - Reglas obligatorias del sistema (seguridad, no diagnosticar, no
      inventar disponibilidad): viven en el código del agente y prevalecen
      sobre `custom_instructions`/`handoff_rules`.
    - Capacidades (agenda, permisos, consumo IA): suscripciones/entitlements.
    - Credenciales y conexiones: `AgentCredential`/`AgentChannel`.

    `status=ready` exige la configuración mínima (constraint de DB + clean).
    `version` sube con cada cambio de contenido, de estado o de habilitación
    (PROD-03B/09C1) y no se mueve en escrituras sin cambios.

    `automatic_attention_enabled` (PROD-09C1): control operativo por comercio,
    independiente del contenido y de `status`. Solo puede estar en `True` con
    la configuración lista; nunca se enciende solo (ni al completar, ni al
    contratar, ni al vincular WhatsApp). Lo escribe solo Platform Admin.
    """

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Borrador'
        READY = 'ready', 'Lista para activar'

    class Tone(models.TextChoices):
        WARM = 'warm', 'Cercano'
        PROFESSIONAL = 'professional', 'Profesional'
        FORMAL = 'formal', 'Formal'

    class Language(models.TextChoices):
        ES_AR = 'es-AR', 'Español (Argentina)'
        ES = 'es', 'Español neutro'

    # Campos editables por las APIs; `status` cuenta para la versión.
    CONTENT_FIELDS = (
        'assistant_name', 'business_category', 'business_description', 'custom_instructions', 'tone',
        'language', 'welcome_message', 'operational_info', 'business_hours', 'services', 'reference_info',
        'faqs', 'handoff_rules',
    )
    # Campos cuyo cambio sube `version` (PROD-03B; habilitación desde PROD-09C1).
    VERSIONED_FIELDS = (*CONTENT_FIELDS, 'status', 'automatic_attention_enabled')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.OneToOneField(
        'business.Business', related_name='receptionist_config', on_delete=models.CASCADE,
    )
    assistant_name = models.CharField(max_length=80, blank=True, validators=[validate_receptionist_text])
    business_category = models.CharField(max_length=80, blank=True, validators=[validate_receptionist_text])
    business_description = models.CharField(max_length=1000, blank=True, validators=[validate_receptionist_text])
    custom_instructions = models.CharField(max_length=4000, blank=True, validators=[validate_receptionist_text])
    tone = models.CharField(max_length=16, choices=Tone.choices, default=Tone.WARM)
    language = models.CharField(max_length=8, choices=Language.choices, default=Language.ES_AR)
    welcome_message = models.CharField(max_length=500, blank=True, validators=[validate_receptionist_text])
    operational_info = models.CharField(max_length=2000, blank=True, validators=[validate_receptionist_text])
    business_hours = models.CharField(max_length=1000, blank=True, validators=[validate_receptionist_text])
    services = models.JSONField(default=list, blank=True, validators=[validate_receptionist_services])
    reference_info = models.CharField(max_length=4000, blank=True, validators=[validate_receptionist_text])
    faqs = models.JSONField(default=list, blank=True, validators=[validate_receptionist_faqs])
    handoff_rules = models.CharField(max_length=2000, blank=True, validators=[validate_receptionist_text])
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    automatic_attention_enabled = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=1, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(check=Q(status__in=['draft', 'ready']), name='receptionist_config_status_valid'),
            models.CheckConstraint(
                check=Q(tone__in=['warm', 'professional', 'formal']), name='receptionist_config_tone_valid',
            ),
            models.CheckConstraint(check=Q(language__in=['es-AR', 'es']), name='receptionist_config_language_valid'),
            models.CheckConstraint(check=Q(version__gt=0), name='receptionist_config_version_positive'),
            # ready ⇒ configuración mínima completa (cubre también update()).
            models.CheckConstraint(
                check=Q(status='draft') | (
                    ~Q(assistant_name='') & ~Q(business_category='') & ~Q(business_description='')
                    & ~Q(welcome_message='') & ~Q(services=[])
                ),
                name='receptionist_config_ready_complete',
            ),
            # PROD-09C1: habilitada ⇒ lista (y por la constraint anterior, completa).
            models.CheckConstraint(
                check=Q(automatic_attention_enabled=False) | Q(status='ready'),
                name='receptionist_config_attention_requires_ready',
            ),
        ]

    def __str__(self) -> str:
        return f'ReceptionistConfig business {self.business_id} v{self.version} ({self.status})'

    def missing_for_ready(self) -> list[str]:
        missing = [f for f in RECEPTIONIST_REQUIRED_FOR_READY if not getattr(self, f).strip()]
        if not self.services:
            missing.append('services')
        return missing

    @property
    def is_ready(self) -> bool:
        return self.status == self.Status.READY and not self.missing_for_ready()

    def clean(self):
        if self.status == self.Status.READY:
            missing = self.missing_for_ready()
            if missing:
                raise ValidationError({'status': f'Configuración incompleta: falta {", ".join(missing)}.'})
        if self.automatic_attention_enabled and not self.is_ready:
            raise ValidationError({
                'automatic_attention_enabled': 'Solo se puede habilitar con la configuración lista.',
            })

    def save(self, *args, **kwargs):
        # Misma validación para todo camino que pase por save() (patrón de
        # LeadAgentState); bulk_create/update() quedan cubiertos solo por las
        # constraints de DB.
        self.full_clean()
        if not self._state.adding:
            stored = (
                type(self).objects.filter(pk=self.pk)
                .values('business_id', 'version', *self.VERSIONED_FIELDS).first()
            )
            if stored is not None:
                if stored['business_id'] != self.business_id:
                    raise ValidationError('ReceptionistConfig.business es inmutable.')
                changed = any(stored[f] != getattr(self, f) for f in self.VERSIONED_FIELDS)
                self.version = stored['version'] + (1 if changed else 0)
        return super().save(*args, **kwargs)


# ── PROD-04B: autorizaciones de WhatsApp (Meta) por conexión ──────────────

class WhatsAppAuthorization(models.Model):
    """Token de acceso de Meta con el que el agente opera uno o más números.

    Distinto de `AgentCredential` (HMAC agente ↔ MiRubro): otra contraparte,
    otro ciclo de vida (lo emite y revoca Meta, puede vencer) y otro alcance.
    Varios `AgentChannel` pueden compartir una misma fila, así que el secreto
    nunca se duplica. Se administra solo por `services.whatsapp_authorizations`.

    - `owner_business`: el negocio dueño (inmutable). `NULL` = autorización
      de plataforma (system user de MiRubro): excepcional, solo administración
      interna; puede cubrir números de varios negocios.
    - Token cifrado con la clave del agente (`crypto.py`); se lee solo con
      `get_token()`. Nunca en `__str__`, logs ni auditoría.
    - `revoked` es local: no revoca el token ante Meta.
    """

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Activa'
        REVOKED = 'revoked', 'Revocada (local)'
        INVALID = 'invalid', 'Inválida (rechazada por Meta)'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner_business = models.ForeignKey(
        'business.Business', related_name='whatsapp_authorizations', null=True, blank=True,
        on_delete=models.CASCADE,
    )
    encrypted_access_token = models.TextField(editable=False)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=Q(status__in=['active', 'revoked', 'invalid']), name='whatsapp_authorization_status_valid',
            ),
            models.CheckConstraint(
                check=Q(encrypted_access_token__startswith=FERNET_TOKEN_PREFIX),
                name='whatsapp_authorization_token_encrypted',
            ),
            models.CheckConstraint(
                check=(Q(status='revoked') & Q(revoked_at__isnull=False)) | (~Q(status='revoked') & Q(revoked_at__isnull=True)),
                name='whatsapp_authorization_revoked_at_coherent',
            ),
        ]

    def set_token(self, plaintext: str) -> None:
        self.encrypted_access_token = encrypt_agent_secret(plaintext)

    def get_token(self) -> str:
        return decrypt_agent_secret(self.encrypted_access_token)

    @property
    def is_platform(self) -> bool:
        return self.owner_business_id is None

    def __str__(self) -> str:
        # Nunca el token (ni cifrado): __repr__ de Django usa __str__.
        scope = 'platform' if self.is_platform else f'business {self.owner_business_id}'
        return f'WhatsAppAuthorization {self.pk} ({scope}, {self.status})'

    def save(self, *args, **kwargs):
        if not self._state.adding and self.pk is not None:
            stored = type(self).objects.filter(pk=self.pk).values_list('owner_business_id', flat=True)
            if stored.exists() and stored.first() != self.owner_business_id:
                raise ValidationError('WhatsAppAuthorization.owner_business es inmutable.')
        super().save(*args, **kwargs)


# PROD-14: campos de AgentChannel que deciden el aislamiento por WABA.
ISOLATION_FIELDS = frozenset({'waba_id', 'phone_number_id', 'business', 'is_active'})
_WABA_LOCK_NAMESPACE = 0x57414241  # 'WABA'


def lock_waba(waba_id: str) -> None:
    """Lock consultivo de transacción por WABA (reentrante en la transacción).
    Lo toman la vinculación, `associate_channel`, la reserva de Embedded Signup
    y `AgentChannel.save()`. Orden global: Business → config → instancia → WABA
    → autorización → canal. Sin WABA no hay nada que bloquear."""
    if waba_id:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))', [_WABA_LOCK_NAMESPACE, waba_id])


def embedded_signup_claim(business_id, waba_id: str, phone_ids) -> str | None:
    """PROD-14, regla mínima para TODAS las vías: ¿otro comercio vinculó por
    Embedded Signup (canal activo) o tiene un alta en curso sobre esta WABA o
    estos números? Devuelve 'waba_shared' | 'signup_in_progress' | None.

    Las vías de servicio la consultan bajo `lock_waba`; `AgentChannel.save()`
    la repite como red de seguridad."""
    phone_ids = {p for p in phone_ids if p}
    if not waba_id and not phone_ids:
        return None
    channel_reach = (Q(waba_id=waba_id) if waba_id else Q(pk__in=[])) | (
        Q(phone_number_id__in=phone_ids) if phone_ids else Q(pk__in=[])
    )
    foreign_es = (
        AgentChannel.objects.filter(is_active=True).exclude(business_id=business_id)
        .filter(Q(embedded_signups__status__in=WhatsAppEmbeddedSignup.LINKED)
                | Q(meta_verification__source='embedded_signup'))
    )
    if foreign_es.filter(channel_reach).exists():
        return 'waba_shared'
    signup_reach = (Q(verified_waba_id=waba_id) if waba_id else Q(pk__in=[])) | (
        Q(verified_phone_number_id__in=phone_ids) if phone_ids else Q(pk__in=[])
    )
    reservations = WhatsAppEmbeddedSignup.objects.filter(
        status__in=WhatsAppEmbeddedSignup.RESERVING,
    ).exclude(business_id=business_id)
    if reservations.filter(signup_reach).exists():
        return 'signup_in_progress'
    return None


def ycloud_exclusivity_conflict(waba_id: str, phone_ids, *, provider: str,
                                exclude_channel=None, business_id=None) -> str | None:
    """YC-1: exclusión mutua entre proveedores (bajo `lock_waba`).

    Una conexión YCloud es DEDICADA: su WABA y su número no pueden estar en
    ningún otro canal activo (de cualquier comercio y proveedor, incluido el
    mismo comercio) ni reservados por un alta de Embedded Signup en curso. La
    regla de la WABA de plataforma compartida (vía asistida, Meta) no cambia:
    entre canales de Meta no se agrega nada. Devuelve un código o `None`.
    """
    phone_ids = {p for p in phone_ids if p}
    reach = (Q(waba_id=waba_id) if waba_id else Q(pk__in=[])) | (
        Q(phone_number_id__in=phone_ids) if phone_ids else Q(pk__in=[])
    )
    active = AgentChannel.objects.filter(is_active=True).filter(reach)
    if exclude_channel is not None:
        active = active.exclude(pk=exclude_channel)
    if provider == AgentChannel.Provider.YCLOUD:
        if active.exists():
            return 'ycloud_waba_in_use'
        signup_reach = (Q(verified_waba_id=waba_id) if waba_id else Q(pk__in=[])) | (
            Q(verified_phone_number_id__in=phone_ids) if phone_ids else Q(pk__in=[])
        )
        if WhatsAppEmbeddedSignup.objects.filter(status__in=WhatsAppEmbeddedSignup.RESERVING).filter(signup_reach).exists():
            return 'ycloud_signup_in_progress'
        return None
    if active.filter(provider=AgentChannel.Provider.YCLOUD).exists():
        return 'ycloud_connection_active'
    return None


def waba_isolation_violations() -> list[dict]:
    """PROD-14 PR 3.2: detección (solo lectura) de la regla de aislamiento sobre
    lo que hay en la base: pares de titularidades de comercios distintos que
    comparten WABA o número cuando alguna es de Embedded Signup. Ejecuta la
    consulta única de `waba_isolation_sql` (la misma con la que 0022 valida los
    datos antes de instalar los triggers), sin depender de funciones de 0022:
    sirve antes de aplicarla, después y con 0022 revertida. Cubre lo que pudo
    escribirse sin triggers (antes de 0022, con `session_replication_role =
    replica` o con los triggers deshabilitados). Solo ids y motivos."""
    from apps.leads.waba_isolation_sql import VIOLATIONS_QUERY

    with connection.cursor() as cursor:
        cursor.execute(
            'SELECT reason, channel_id, other_channel_id, signup_id, business_id, other_business_id '
            f'FROM ({VIOLATIONS_QUERY}) v ORDER BY reason, business_id, other_business_id'
        )
        rows = cursor.fetchall()
    keys = ('reason', 'channel_id', 'other_channel_id', 'signup_id', 'business_id', 'other_business_id')
    return [
        {key: (str(value) if isinstance(value, uuid.UUID) else value) for key, value in zip(keys, row)}
        for row in rows
    ]


class WhatsAppEmbeddedSignup(models.Model):
    """PROD-14: un intento de Embedded Signup iniciado por un usuario del comercio.

    Lo administra solo `services.whatsapp_embedded_signup`. Correlación: el
    intento nace en el servidor (`start`) atado a Business, usuario y membership,
    con un token de intento de un solo uso del que solo se guarda el hash. NO
    vincula criptográficamente el `code` de Meta con la ventana que lo generó
    (Embedded Signup no acepta `state`): eso lo acotan la verificación en Meta y
    el aislamiento por WABA.

    Secretos (solo cifrados, nunca en respuestas, logs ni auditoría):
    - `encrypted_access_token`: business token entre el canje y la vinculación;
      vacío en estados terminales y después de vincular (constraint).
    - `encrypted_registration_pin`: PIN de registro generado por el servidor;
      se conserva solo si el registro llegó a intentarse (Meta pide guardarlo).
    El `code` y el token de intento nunca se guardan: solo su HMAC.
    """

    class Status(models.TextChoices):
        STARTED = 'started', 'Iniciado'
        EXCHANGING = 'exchanging', 'Canjeando código'
        EXCHANGED = 'exchanged', 'Token obtenido'
        REGISTERING = 'registering', 'Registrando número'
        REGISTERED = 'registered', 'Número listo'
        LINKED = 'linked', 'Vinculado'
        COMPLETED = 'completed', 'Completado'
        FAILED = 'failed', 'Fallido'
        CANCELED = 'canceled', 'Cancelado'
        EXPIRED = 'expired', 'Vencido'

    class OnboardingMode(models.TextChoices):
        UNKNOWN = '', 'Sin determinar'
        CLOUD_API = 'cloud_api', 'Cloud API'
        COEXISTENCE = 'coexistence', 'Coexistencia con la app WhatsApp Business'

    class Registration(models.TextChoices):
        PENDING = '', 'Sin decidir'
        NOT_REQUIRED = 'not_required', 'No requerido'
        PERFORMED = 'performed', 'Realizado'

    TERMINAL = ('completed', 'failed', 'canceled', 'expired')
    # Intentos que reservan WABA y número verificados (bloquean otras altas).
    RESERVING = ('exchanged', 'registering', 'registered', 'linked')
    # Canal ya vinculado por este alta (vale para la regla mínima de aislamiento).
    LINKED = ('linked', 'completed')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='whatsapp_embedded_signups', on_delete=models.CASCADE)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='whatsapp_embedded_signups', null=True, on_delete=models.SET_NULL,
    )
    membership_id_at_start = models.BigIntegerField(null=True, editable=False)
    attempt_token_digest = models.CharField(max_length=64, editable=False)
    code_digest = models.CharField(max_length=64, null=True, unique=True, editable=False)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.STARTED)
    declared_event = models.CharField(max_length=48, blank=True, default='')
    onboarding_mode = models.CharField(max_length=16, choices=OnboardingMode.choices, blank=True, default='')
    claimed_waba_id = models.CharField(max_length=32, blank=True, default='')
    claimed_phone_number_id = models.CharField(max_length=32, blank=True, default='')
    meta_business_id = models.CharField(max_length=32, blank=True, default='')
    verified_waba_id = models.CharField(max_length=32, blank=True, default='')
    verified_phone_number_id = models.CharField(max_length=32, blank=True, default='')
    encrypted_access_token = models.TextField(blank=True, default='', editable=False)
    encrypted_registration_pin = models.TextField(blank=True, default='', editable=False)
    registration = models.CharField(max_length=16, choices=Registration.choices, blank=True, default='')
    registration_attempts = models.PositiveSmallIntegerField(default=0)
    phone_state_before = models.JSONField(null=True, blank=True)
    phone_state_after = models.JSONField(null=True, blank=True)
    channel = models.ForeignKey(
        AgentChannel, related_name='embedded_signups', null=True, blank=True, on_delete=models.SET_NULL,
    )
    failed_step = models.CharField(max_length=32, blank=True, default='')
    failure_code = models.CharField(max_length=64, blank=True, default='')
    retryable = models.BooleanField(default=False)
    cancel_step = models.CharField(max_length=64, blank=True, default='')
    meta_error_code = models.CharField(max_length=32, blank=True, default='')
    meta_session_id = models.CharField(max_length=128, blank=True, default='')
    result = models.JSONField(null=True, blank=True)
    lease_generation = models.PositiveIntegerField(default=0)
    lease_until = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    resume_deadline = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['business', '-created_at'], name='wa_signup_business_idx'),
            models.Index(fields=['status', 'updated_at'], name='wa_signup_status_idx'),
        ]
        constraints = [
            models.CheckConstraint(
                check=Q(status__in=[
                    'started', 'exchanging', 'exchanged', 'registering', 'registered', 'linked',
                    'completed', 'failed', 'canceled', 'expired',
                ]),
                name='wa_signup_status_valid',
            ),
            models.CheckConstraint(
                check=Q(encrypted_access_token='') | Q(encrypted_access_token__startswith=FERNET_TOKEN_PREFIX),
                name='wa_signup_token_encrypted',
            ),
            models.CheckConstraint(
                check=Q(encrypted_registration_pin='') | Q(encrypted_registration_pin__startswith=FERNET_TOKEN_PREFIX),
                name='wa_signup_pin_encrypted',
            ),
            # El business token temporal nunca sobrevive a la vinculación ni a un estado terminal.
            models.CheckConstraint(
                check=~Q(status__in=['linked', 'completed', 'failed', 'canceled', 'expired']) | Q(encrypted_access_token=''),
                name='wa_signup_no_token_after_link',
            ),
            # Reservas: WABA y número verificados solo en un intento en curso a la vez.
            models.UniqueConstraint(
                fields=['verified_phone_number_id'],
                condition=Q(status__in=['exchanged', 'registering', 'registered', 'linked']) & ~Q(verified_phone_number_id=''),
                name='wa_signup_one_open_per_phone',
            ),
            models.UniqueConstraint(
                fields=['verified_waba_id'],
                condition=Q(status__in=['exchanged', 'registering', 'registered', 'linked']) & ~Q(verified_waba_id=''),
                name='wa_signup_one_open_per_waba',
            ),
        ]

    def __str__(self) -> str:
        # Nunca secretos ni digests.
        return f'WhatsAppEmbeddedSignup {self.pk} (business {self.business_id}, {self.status})'


class WhatsAppDisconnection(models.Model):
    """PROD-14 PR 3: desconexión voluntaria, por el comercio, de un canal de
    WhatsApp vinculado por Embedded Signup.

    La administra solo `services.whatsapp_disconnection`. La parte LOCAL
    (canal inactivo, autorización propia revocada, atención pausada si hace
    falta) ocurre en una sola transacción y ya bloquea al agente: la credencial
    deja de entregarse. La parte REMOTA (desuscribir la app de los webhooks de
    la WABA) es posterior, idempotente y reintentable; su estado queda acá.

    Desconectar NO borra la cuenta de WhatsApp Business, la WABA, el número,
    conversaciones ni leads, ni revoca el token ante Meta (Meta no documenta un
    endpoint para revocar el token de integración del comercio): el token
    cifrado se descarta localmente al terminar.
    """

    class Status(models.TextChoices):
        IN_PROGRESS = 'in_progress', 'Limpieza remota en curso'
        ACTION_REQUIRED = 'action_required', 'Limpieza remota pendiente de reintento'
        COMPLETED = 'completed', 'Completada'

    class Webhook(models.TextChoices):
        PENDING = 'pending', 'Pendiente'
        UNSUBSCRIBED = 'unsubscribed', 'App desuscripta de la WABA'
        KEPT_IN_USE = 'kept_in_use', 'Se mantiene: otro canal activo usa la WABA'
        NOT_APPLICABLE = 'not_applicable', 'No corresponde (autorización de plataforma o sin WABA)'
        ACCESS_LOST = 'access_lost', 'Meta ya no acepta la credencial: nada que desuscribir con ella'
        # PR 3.1: la desuscripción no se pudo confirmar dentro del plazo (o el
        # equipo cerró el caso): la credencial se descartó igual.
        UNCONFIRMED = 'unconfirmed', 'Desuscripción no confirmada: credencial descartada'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='whatsapp_disconnections', on_delete=models.CASCADE)
    channel = models.OneToOneField(AgentChannel, related_name='disconnection', on_delete=models.CASCADE)
    authorization = models.ForeignKey(
        WhatsAppAuthorization, related_name='disconnections', null=True, blank=True, on_delete=models.SET_NULL,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='whatsapp_disconnections', null=True, blank=True,
        on_delete=models.SET_NULL,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.IN_PROGRESS)
    waba_id = models.CharField(max_length=32, blank=True, default='')
    phone_number_id = models.CharField(max_length=32)
    attention_paused = models.BooleanField(default=False)
    authorization_revoked = models.BooleanField(default=False)
    webhook = models.CharField(max_length=16, choices=Webhook.choices, default=Webhook.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error_code = models.CharField(max_length=64, blank=True, default='')
    lease_until = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    # PR 3.1: sin reintento automático restante (o error no reintentable):
    # queda para el equipo (`manage.py whatsapp_disconnection_escalations`).
    escalated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['business', '-created_at'], name='wa_disconnect_business_idx'),
            models.Index(fields=['status', 'next_retry_at'], name='wa_disconnect_retry_idx'),
        ]
        constraints = [
            models.CheckConstraint(
                check=Q(status__in=['in_progress', 'action_required', 'completed']), name='wa_disconnect_status_valid',
            ),
            models.CheckConstraint(
                check=Q(webhook__in=['pending', 'unsubscribed', 'kept_in_use', 'not_applicable', 'access_lost', 'unconfirmed']),
                name='wa_disconnect_webhook_valid',
            ),
            # Completada ⇔ la parte remota ya se resolvió.
            models.CheckConstraint(
                check=(Q(status='completed') & ~Q(webhook='pending') & Q(completed_at__isnull=False))
                | (~Q(status='completed') & Q(webhook='pending') & Q(completed_at__isnull=True)),
                name='wa_disconnect_completed_coherent',
            ),
        ]

    def __str__(self) -> str:
        return f'WhatsAppDisconnection {self.pk} (business {self.business_id}, {self.status})'


class MetaDataDeletionRequest(models.Model):
    """PROD-14 PR 3: solicitud de eliminación de datos recibida de Meta
    (Data Deletion Request Callback, `signed_request` verificado).

    Meta identifica a la persona solo con su id de usuario de la app (ASID).
    Mi Rubro no guarda datos indexados por ese id, así que la solicitud NO se
    puede asociar automáticamente a un comercio ni a sus datos. PR 3.1: eso NO
    significa que no haya datos (la persona pudo escribirle a un comercio por
    WhatsApp): queda `review_pending` con `identification=unidentifiable`
    hasta una revisión manual (`manage.py review_meta_data_deletion`), que
    solo REGISTRA la decisión. Nada se borra automáticamente.

    Del id se guarda solo un HMAC (deduplicación), nunca el valor.
    `confirmation_code` es público por diseño (Meta se lo muestra a la persona
    para consultar el estado). Sin datos personales ni de comercios acá.
    """

    class Status(models.TextChoices):
        RECEIVED = 'received', 'Recibida'
        REVIEW_PENDING = 'review_pending', 'Revisión pendiente'
        NO_DATA_CONFIRMED = 'no_data_confirmed', 'Ausencia de datos confirmada'
        DELETED = 'deleted', 'Eliminación completada'
        ERROR = 'error', 'Error'

    class Identification(models.TextChoices):
        PENDING = 'pending', 'Sin evaluar'
        UNIDENTIFIABLE = 'unidentifiable', 'Solicitante no identificable automáticamente'
        IDENTIFIED = 'identified', 'Solicitante identificado en la revisión'

    FINAL = ('no_data_confirmed', 'deleted')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    confirmation_code = models.CharField(max_length=32, unique=True, editable=False)
    user_digest = models.CharField(max_length=64, editable=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RECEIVED)
    identification = models.CharField(max_length=16, choices=Identification.choices, default=Identification.PENDING)
    issued_at = models.DateTimeField(null=True, blank=True)
    requests_count = models.PositiveIntegerField(default=1)
    # Revisión manual (solo registro): quién, cuándo y una nota operativa sin
    # datos personales ni de comercios.
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='meta_data_deletion_reviews', null=True, blank=True,
        on_delete=models.SET_NULL,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=280, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                check=Q(status__in=['received', 'review_pending', 'no_data_confirmed', 'deleted', 'error']),
                name='meta_deletion_status_valid',
            ),
            models.CheckConstraint(
                check=Q(identification__in=['pending', 'unidentifiable', 'identified']),
                name='meta_deletion_identification_valid',
            ),
            # Un estado final siempre tiene revisión registrada.
            models.CheckConstraint(
                check=~Q(status__in=['no_data_confirmed', 'deleted']) | Q(reviewed_at__isnull=False),
                name='meta_deletion_final_reviewed',
            ),
            # Una solicitud por persona: las repetidas devuelven el mismo código.
            models.UniqueConstraint(fields=['user_digest'], name='meta_deletion_one_per_user'),
        ]

    def __str__(self) -> str:
        return f'MetaDataDeletionRequest {self.pk} ({self.status})'


class WhatsAppCredentialRejection(models.Model):
    """PROD-14 PR 3.1: Meta rechazó la credencial de un canal al enviar (lo
    informa el agente). Un rechazo NO invalida nada por sí solo:

    - `token`: código 190/102/0 (token vencido, revocado o inválido según la
      documentación de Meta). Se confirma con `debug_token` antes de marcar la
      autorización `invalid` (mismo bloqueo que ya usa el agente). Un rechazo
      transitorio o no reproducible no cambia nada.
    - `permission`: código 10, 3 o 200-299 (permiso no otorgado o quitado).
      Queda registrado para el equipo; no se invalida automáticamente.

    Las autorizaciones de plataforma (compartidas por varios comercios) nunca
    se invalidan por esta vía: queda `recorded` para el equipo. Un rechazo de
    una conexión anterior (`connection_ref` distinto del actual) no toca la
    conexión vigente. Sin tokens ni respuestas de Meta.
    """

    class Category(models.TextChoices):
        TOKEN = 'token', 'Token rechazado'
        PERMISSION = 'permission', 'Permiso rechazado'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendiente de confirmación'
        CONFIRMED = 'confirmed', 'Invalidación confirmada'
        NOT_CONFIRMED = 'not_confirmed', 'Meta acepta la credencial'
        INCONCLUSIVE = 'inconclusive', 'Sin confirmar: revisión del equipo'
        RECORDED = 'recorded', 'Registrado para el equipo'
        STALE = 'stale', 'La autorización ya no estaba vigente'

    OPEN = ('pending',)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey(
        'business.Business', related_name='whatsapp_credential_rejections', on_delete=models.CASCADE,
    )
    channel = models.ForeignKey(AgentChannel, related_name='credential_rejections', on_delete=models.CASCADE)
    authorization = models.ForeignKey(
        WhatsAppAuthorization, related_name='credential_rejections', null=True, on_delete=models.SET_NULL,
    )
    connection_ref = models.CharField(max_length=80)
    category = models.CharField(max_length=16, choices=Category.choices)
    meta_code = models.IntegerField()
    meta_subcode = models.IntegerField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    reports_count = models.PositiveIntegerField(default=1)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error_code = models.CharField(max_length=64, blank=True, default='')
    next_check_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', 'next_check_at'], name='wa_cred_reject_check_idx')]
        constraints = [
            models.CheckConstraint(check=Q(category__in=['token', 'permission']), name='wa_cred_reject_category_valid'),
            models.CheckConstraint(
                check=Q(status__in=['pending', 'confirmed', 'not_confirmed', 'inconclusive', 'recorded', 'stale']),
                name='wa_cred_reject_status_valid',
            ),
            # Una confirmación abierta por conexión: los reportes repetidos suman.
            models.UniqueConstraint(
                fields=['connection_ref', 'category'], condition=Q(status='pending'), name='wa_cred_reject_one_open',
            ),
        ]

    def __str__(self) -> str:
        return f'WhatsAppCredentialRejection {self.pk} ({self.category}, {self.status})'


class PrivacyRequest(models.Model):
    """PROD-14 PR 4.2: solicitud de privacidad sobre datos de la Recepcionista IA.

    Tipos implementados (ver docs/PROD14_PR4_2_PRIVACIDAD_RETENCION_ELIMINACION.md):
    - `meta_data_deletion` (B): seguimiento de una `MetaDataDeletionRequest`.
      Quien la pide desde Facebook NO es por eso el titular de un contacto ni
      el dueño de un comercio: nunca se «completa». Se resuelve
      (`scope_resolved`) por decisión explícita, con el alcance revisado y
      todas sus hijas C (identidad verificada propia) cerradas; eso no
      declara cumplimiento ante Meta ni cambia su estado público.
    - `contact_data_deletion` (C): datos de UN contacto en UN comercio.
    - `receptionist_data_deletion` (D): datos de la Recepcionista IA de UN
      comercio (conversaciones y leads), con el canal ya desconectado.
    La desconexión (A) es `WhatsAppDisconnection` y la baja del comercio (E)
    queda fuera de este PR.

    Nunca guarda el teléfono en claro: cifrado mientras la solicitud está
    abierta (lo necesita la ejecución) y descartado al cerrarla; un HMAC por
    comercio para deduplicar y los últimos 4 dígitos para mostrar. Sin
    contenido de conversaciones en `dry_run`, `execution` ni `verification`
    (solo categorías, cantidades, códigos y fechas).
    """

    class Kind(models.TextChoices):
        META_DATA_DELETION = 'meta_data_deletion', 'Solicitud de eliminación de Meta'
        CONTACT_DATA_DELETION = 'contact_data_deletion', 'Datos de un contacto'
        RECEPTIONIST_DATA_DELETION = 'receptionist_data_deletion', 'Datos de la Recepcionista IA del comercio'

    class Status(models.TextChoices):
        RECEIVED = 'received', 'Recibida'
        REVIEW_PENDING = 'review_pending', 'Revisión pendiente'
        IDENTITY_VERIFIED = 'identity_verified', 'Identidad y alcance verificados'
        DRY_RUN_READY = 'dry_run_ready', 'Simulación lista'
        APPROVED = 'approved', 'Aprobada'
        EXECUTING = 'executing', 'En ejecución'
        PARTIALLY_COMPLETED = 'partially_completed', 'Ejecución parcial (error recuperable)'
        # Solo C y D: eliminación VERIFICADA en Mi Rubro y en el agente (alcance
        # de la Recepcionista IA). No abarca Turnos, Clientes, Meta, el
        # proveedor de IA ni los respaldos (ver `verification.result`).
        COMPLETED = 'completed', 'Eliminación verificada (Recepcionista IA)'
        REJECTED = 'rejected', 'Rechazada'
        CLOSED_NO_DATA = 'closed_no_data', 'Cerrada sin datos'
        # Solo B: alcance revisado y todas las hijas resueltas. NO declara el
        # cumplimiento ante Meta ni cambia el estado público de la solicitud
        # de Meta (pendiente de validar el procedimiento).
        SCOPE_RESOLVED = 'scope_resolved', 'Alcance resuelto (cumplimiento ante Meta sin declarar)'

    class RequesterType(models.TextChoices):
        CONTACT = 'contact', 'Titular del contacto'
        BUSINESS_OWNER = 'business_owner', 'Dueño del comercio'
        BUSINESS_STAFF = 'business_staff', 'Personal del comercio'
        META_USER = 'meta_user', 'Usuario de Facebook (callback de Meta)'
        UNKNOWN = 'unknown', 'Sin determinar'

    class ReceivedVia(models.TextChoices):
        META_CALLBACK = 'meta_callback', 'Callback de Meta'
        EMAIL = 'email', 'Email'
        WHATSAPP = 'whatsapp', 'WhatsApp'
        SUPPORT_TICKET = 'support_ticket', 'Ticket de soporte'
        OTHER = 'other', 'Otro'

    class IdentityStatus(models.TextChoices):
        UNVERIFIED = 'unverified', 'Sin verificar'
        VERIFIED = 'verified', 'Verificada'
        INSUFFICIENT = 'insufficient', 'Insuficiente'

    OPEN = ('received', 'review_pending', 'identity_verified', 'dry_run_ready', 'approved', 'executing',
            'partially_completed')
    FINAL = ('completed', 'rejected', 'closed_no_data', 'scope_resolved')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.RECEIVED)
    requester_type = models.CharField(max_length=16, choices=RequesterType.choices, default=RequesterType.UNKNOWN)
    received_via = models.CharField(max_length=16, choices=ReceivedVia.choices)
    # SET_NULL + copia del id: la evidencia sobrevive a una futura baja (E).
    business = models.ForeignKey(
        'business.Business', related_name='privacy_requests', null=True, blank=True, on_delete=models.SET_NULL,
    )
    business_ref = models.PositiveBigIntegerField(null=True, blank=True)
    meta_request = models.OneToOneField(
        MetaDataDeletionRequest, related_name='privacy_request', null=True, blank=True, on_delete=models.PROTECT,
    )
    parent = models.ForeignKey('self', related_name='children', null=True, blank=True, on_delete=models.PROTECT)
    # Identidad y autoridad (revisión manual registrada).
    identity_status = models.CharField(max_length=16, choices=IdentityStatus.choices, default=IdentityStatus.UNVERIFIED)
    identity_method = models.CharField(max_length=40, blank=True, default='')
    authority_basis = models.CharField(max_length=40, blank=True, default='')
    identity_evidence = models.JSONField(default=dict, blank=True)
    identity_reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='privacy_identity_reviews', null=True, blank=True,
        on_delete=models.SET_NULL,
    )
    identity_reviewed_at = models.DateTimeField(null=True, blank=True)
    subject_phone_encrypted = models.TextField(blank=True, default='')
    subject_digest = models.CharField(max_length=64, blank=True, default='', db_index=True)
    subject_last4 = models.CharField(max_length=4, blank=True, default='')
    # Simulación (dry-run): categorías, cantidades, dependencias, impedimentos.
    dry_run = models.JSONField(default=dict, blank=True)
    dry_run_fingerprint = models.CharField(max_length=64, blank=True, default='')
    # Identidad del alcance simulado (ids técnicos y relaciones, sin contenido
    # ni datos personales): la ejecución y sus reintentos se comparan contra
    # esto. Interno: la API no lo expone.
    scope_snapshot = models.JSONField(default=dict, blank=True)
    dry_run_at = models.DateTimeField(null=True, blank=True)
    dry_run_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='privacy_dry_runs', null=True, blank=True, on_delete=models.SET_NULL,
    )
    # Aprobación ligada a la huella de la simulación.
    approved_fingerprint = models.CharField(max_length=64, blank=True, default='')
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='privacy_approvals', null=True, blank=True, on_delete=models.SET_NULL,
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    # Ejecución coordinada (por sistema) y verificación posterior.
    execution_key = models.UUIDField(null=True, blank=True, unique=True)
    execution = models.JSONField(default=dict, blank=True)
    execution_attempts = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=64, blank=True, default='')
    executed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='privacy_executions', null=True, blank=True, on_delete=models.SET_NULL,
    )
    execution_started_at = models.DateTimeField(null=True, blank=True)
    # Arrendamiento del intento en curso: otra ejecución (o la misma
    # solicitud) no arranca mientras no venza; vencido, un reintento retoma
    # una ejecución interrumpida (las dos partes son idempotentes).
    execution_lease_until = models.DateTimeField(null=True, blank=True)
    verification = models.JSONField(default=dict, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    closed_reason = models.CharField(max_length=40, blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='privacy_requests_created', null=True, blank=True,
        on_delete=models.SET_NULL,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', 'created_at'], name='privacy_req_status_idx')]
        constraints = [
            models.CheckConstraint(
                check=Q(kind__in=['meta_data_deletion', 'contact_data_deletion', 'receptionist_data_deletion']),
                name='privacy_req_kind_valid',
            ),
            models.CheckConstraint(
                check=Q(status__in=[
                    'received', 'review_pending', 'identity_verified', 'dry_run_ready', 'approved', 'executing',
                    'partially_completed', 'completed', 'rejected', 'closed_no_data', 'scope_resolved',
                ]),
                name='privacy_req_status_valid',
            ),
            # «Completada» solo con verificación registrada (nunca por decisión).
            models.CheckConstraint(
                check=~Q(status='completed') | Q(verified_at__isnull=False, completed_at__isnull=False),
                name='privacy_req_completed_verified',
            ),
            # Solo C y D se completan; solo B se resuelve por alcance.
            models.CheckConstraint(
                check=~Q(status='completed') | ~Q(kind='meta_data_deletion'),
                name='privacy_req_meta_never_completed',
            ),
            models.CheckConstraint(
                check=~Q(status='scope_resolved') | Q(kind='meta_data_deletion'),
                name='privacy_req_scope_resolved_only_meta',
            ),
            # Una Meta B solo nace de una MetaDataDeletionRequest.
            models.CheckConstraint(
                check=~Q(kind='meta_data_deletion') | Q(meta_request__isnull=False),
                name='privacy_req_meta_has_request',
            ),
            # Más allá de la identidad, C y D exigen comercio e identidad verificada.
            models.CheckConstraint(
                check=Q(kind='meta_data_deletion') | Q(status__in=['received', 'review_pending', 'rejected',
                                                                   'closed_no_data'])
                | Q(business_ref__isnull=False, identity_status='verified'),
                name='privacy_req_scope_needs_verified_business',
            ),
            models.CheckConstraint(
                check=~Q(kind='contact_data_deletion') | Q(status__in=['received', 'review_pending', 'rejected',
                                                                      'closed_no_data'])
                | ~Q(subject_digest=''),
                name='privacy_req_contact_needs_subject',
            ),
            # Una sola solicitud de contacto abierta por (comercio, contacto).
            models.UniqueConstraint(
                fields=['business_ref', 'subject_digest'],
                condition=Q(kind='contact_data_deletion') & ~Q(subject_digest='') & Q(status__in=[
                    'received', 'review_pending', 'identity_verified', 'dry_run_ready', 'approved', 'executing',
                    'partially_completed',
                ]),
                name='privacy_req_one_open_per_contact',
            ),
            models.UniqueConstraint(
                fields=['business_ref'],
                condition=Q(kind='receptionist_data_deletion') & Q(status__in=[
                    'received', 'review_pending', 'identity_verified', 'dry_run_ready', 'approved', 'executing',
                    'partially_completed',
                ]),
                name='privacy_req_one_open_receptionist',
            ),
        ]

    def __str__(self) -> str:
        return f'PrivacyRequest {self.pk} ({self.kind}, {self.status})'


class PrivacyErasureTombstone(models.Model):
    """PROD-14 PR 4.2: marca de datos eliminados para que NO se recreen.

    La escribe la ejecución ANTES de borrar. El receiver la consulta: un
    `lead.sync` tardío de un lead eliminado, o de un episodio del mismo
    contacto abierto antes del corte, se rechaza (409 `contact_erased`, que el
    agente trata como no reintentable), y los mensajes anteriores al corte de
    un episodio nuevo se descartan. Lo posterior al corte (el contacto que
    vuelve a escribir) son datos nuevos y se aceptan.
    Sin datos personales: HMAC del contacto por comercio e ids técnicos.
    """

    class Scope(models.TextChoices):
        CONTACT = 'contact', 'Contacto'
        BUSINESS = 'business', 'Recepcionista IA del comercio'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='privacy_tombstones', on_delete=models.CASCADE)
    privacy_request = models.ForeignKey(
        PrivacyRequest, related_name='tombstones', null=True, blank=True, on_delete=models.SET_NULL,
    )
    scope = models.CharField(max_length=16, choices=Scope.choices)
    subject_digest = models.CharField(max_length=64, blank=True, default='')
    cutoff_at = models.DateTimeField()
    erased_external_lead_ids = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['business', 'subject_digest'], name='privacy_tomb_subject_idx')]
        constraints = [
            models.CheckConstraint(check=Q(scope__in=['contact', 'business']), name='privacy_tomb_scope_valid'),
            models.CheckConstraint(
                check=~Q(scope='contact') | ~Q(subject_digest=''), name='privacy_tomb_contact_has_subject',
            ),
        ]

    def __str__(self) -> str:
        return f'PrivacyErasureTombstone {self.pk} ({self.scope})'


# ── YC-1: YCloud como proveedor de WhatsApp en coexistencia ─────────────────

YCLOUD_ENDPOINT_REF_REGEX = r'^[0-9a-f]{64}$'
YCLOUD_WEBHOOK_ENDPOINT_ID_REGEX = r'^[A-Za-z0-9_-]{1,64}$'
YCLOUD_AUTHORIZATION_REF_REGEX = r'^[A-Za-z0-9][A-Za-z0-9 ._:/#-]{2,119}$'
BUILD_REF_REGEX = r'^[A-Za-z0-9][A-Za-z0-9._:@/+-]{6,119}$'


class YCloudConnection(models.Model):
    """YC-1: credenciales y estado de UNA conexión YCloud de UN canal.

    Cardinalidad (piloto): 1 conexión ↔ 1 `AgentChannel` (provider='ycloud')
    ↔ 1 comercio ↔ 1 instancia del agente; como máximo una conexión no
    revocada por comercio y por endpoint de webhook. Comercio, instancia,
    canal y `endpoint_ref` son inmutables (trigger `leads_ycloudconnection_guard`,
    0024): una conexión nunca se reasigna; reconectar = canal y conexión nuevos.

    Identificadores (separados a propósito):
    - del número: en el canal (`phone_number_id` REAL de Meta, `waba_id`,
      `display_phone_e164`); nunca inventados.
    - `endpoint_ref`: opaco, generado por Mi Rubro, solo enruta el webhook del
      agente (`/webhooks/ycloud/<endpoint_ref>`). NO autentica nada.
    - `webhook_endpoint_id`: id del endpoint en YCloud (lo informa el panel).
    - `credential_generation`: sube con cada rotación de API key o secreto;
      deriva `connection_ref` (contrato v3) e invalida aprobaciones y mensajes
      pendientes de generaciones anteriores.

    Secretos (Fernet, clave del agente): API key de YCloud y secreto de firma
    del webhook. Nunca en `__str__`, admin, serializers, logs ni auditoría.

    Estado (`status`): active | restricted (restricción de YCloud/Meta
    registrada; se levanta solo por administración) | revoked (terminal).
    Aprobación operativa de respuestas automáticas: `autoreply_approved_*`,
    válida solo para la generación aprobada y con la conexión activa.
    Tratamiento de datos: la vinculación exige la referencia a la autorización
    escrita del comercio y la revisión registrada (antes de vincular un número
    real, no solo antes de encender el bot). Importación de historial: siempre
    deshabilitada.
    """

    class Status(models.TextChoices):
        ACTIVE = 'active', 'Activa'
        RESTRICTED = 'restricted', 'Restringida'
        REVOKED = 'revoked', 'Revocada'

    class RestrictionScope(models.TextChoices):
        NONE = '', 'Sin restricción'
        WABA = 'waba', 'WABA'
        PHONE = 'phone', 'Número'

    HISTORY_IMPORT_DISABLED = 'disabled'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.OneToOneField(AgentChannel, related_name='ycloud_connection', on_delete=models.PROTECT)
    business = models.ForeignKey('business.Business', related_name='ycloud_connections', on_delete=models.PROTECT)
    agent_instance = models.ForeignKey(AgentInstance, related_name='ycloud_connections', on_delete=models.PROTECT)
    endpoint_ref = models.CharField(max_length=64, unique=True, editable=False)
    webhook_endpoint_id = models.CharField(max_length=64)
    encrypted_api_key = models.TextField(editable=False)
    encrypted_webhook_secret = models.TextField(editable=False)
    credential_generation = models.PositiveIntegerField(default=1, editable=False)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    restriction_scope = models.CharField(max_length=8, choices=RestrictionScope.choices, blank=True, default='')
    restriction_code = models.CharField(max_length=48, blank=True, default='')
    restricted_at = models.DateTimeField(null=True, blank=True)
    restriction_cleared_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_code = models.CharField(max_length=48, blank=True, default='')
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='+', null=True, blank=True, on_delete=models.SET_NULL,
    )
    autoreply_approved_at = models.DateTimeField(null=True, blank=True)
    autoreply_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='+', null=True, blank=True, on_delete=models.SET_NULL,
    )
    autoreply_approved_generation = models.PositiveIntegerField(null=True, blank=True)
    data_processing_authorization_ref = models.CharField(max_length=120)
    data_processing_reviewed_at = models.DateTimeField()
    data_processing_reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='+', null=True, on_delete=models.SET_NULL,
    )
    history_import = models.CharField(max_length=16, default=HISTORY_IMPORT_DISABLED, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='+', null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                check=Q(status__in=['active', 'restricted', 'revoked']), name='ycloud_conn_status_valid',
            ),
            models.CheckConstraint(check=Q(endpoint_ref__regex=YCLOUD_ENDPOINT_REF_REGEX), name='ycloud_conn_endpoint_ref_format'),
            models.CheckConstraint(
                check=Q(webhook_endpoint_id__regex=YCLOUD_WEBHOOK_ENDPOINT_ID_REGEX), name='ycloud_conn_endpoint_id_format',
            ),
            models.CheckConstraint(
                check=Q(encrypted_api_key__startswith=FERNET_TOKEN_PREFIX), name='ycloud_conn_api_key_encrypted',
            ),
            models.CheckConstraint(
                check=Q(encrypted_webhook_secret__startswith=FERNET_TOKEN_PREFIX), name='ycloud_conn_secret_encrypted',
            ),
            models.CheckConstraint(check=Q(credential_generation__gt=0), name='ycloud_conn_generation_positive'),
            models.CheckConstraint(check=Q(history_import='disabled'), name='ycloud_conn_history_import_disabled'),
            models.CheckConstraint(
                check=Q(data_processing_authorization_ref__regex=YCLOUD_AUTHORIZATION_REF_REGEX),
                name='ycloud_conn_data_authorization_ref',
            ),
            # revoked ⇔ revoked_at y código.
            models.CheckConstraint(
                check=(Q(status='revoked') & Q(revoked_at__isnull=False) & ~Q(revoked_code=''))
                | (~Q(status='revoked') & Q(revoked_at__isnull=True) & Q(revoked_code='')),
                name='ycloud_conn_revoked_coherent',
            ),
            # restricted ⇔ alcance, código y fecha.
            models.CheckConstraint(
                check=(Q(status='restricted') & ~Q(restriction_scope='') & ~Q(restriction_code='') & Q(restricted_at__isnull=False))
                | (~Q(status='restricted') & Q(restriction_scope='') & Q(restriction_code='') & Q(restricted_at__isnull=True)),
                name='ycloud_conn_restricted_coherent',
            ),
            models.CheckConstraint(
                check=Q(restriction_scope__in=['', 'waba', 'phone']), name='ycloud_conn_restriction_scope_valid',
            ),
            # Aprobación completa o ausente, y nunca de una generación futura.
            models.CheckConstraint(
                check=(Q(autoreply_approved_at__isnull=True) & Q(autoreply_approved_generation__isnull=True))
                | (Q(autoreply_approved_at__isnull=False) & Q(autoreply_approved_generation__isnull=False)
                   & Q(autoreply_approved_generation__lte=F('credential_generation'))),
                name='ycloud_conn_approval_coherent',
            ),
            # Piloto: una conexión no revocada por comercio y por endpoint de YCloud.
            models.UniqueConstraint(
                fields=['business'], condition=~Q(status='revoked'), name='ycloud_conn_one_open_per_business',
            ),
            models.UniqueConstraint(
                fields=['webhook_endpoint_id'], condition=~Q(status='revoked'), name='ycloud_conn_one_open_per_endpoint',
            ),
        ]

    def set_api_key(self, plaintext: str) -> None:
        self.encrypted_api_key = encrypt_agent_secret(plaintext)

    def get_api_key(self) -> str:
        return decrypt_agent_secret(self.encrypted_api_key)

    def set_webhook_secret(self, plaintext: str) -> None:
        self.encrypted_webhook_secret = encrypt_agent_secret(plaintext)

    def get_webhook_secret(self) -> str:
        return decrypt_agent_secret(self.encrypted_webhook_secret)

    @property
    def autoreply_approval_current(self) -> bool:
        return (
            self.autoreply_approved_at is not None
            and self.autoreply_approved_generation == self.credential_generation
        )

    def __str__(self) -> str:
        # Nunca secretos (ni cifrados): __repr__ de Django usa __str__.
        return f'YCloudConnection {self.pk} (business {self.business_id}, {self.status}, gen {self.credential_generation})'


class YCloudConnectionEvent(models.Model):
    """YC-1: evento de cuenta o número de YCloud, normalizado por el agente.

    Deduplicación por `(connection, provider_event_id)` (el `id` del sobre de
    YCloud). Se guarda solo lo necesario para decidir y auditar: tipo
    normalizado, alcance, ids de WABA/número, fecha del proveedor y resultado.
    Sin payloads crudos, nombres ni datos de pacientes.
    """

    class Kind(models.TextChoices):
        WABA_RESTRICTED = 'waba_restricted', 'Restricción de la WABA'
        WABA_DISABLED = 'waba_disabled', 'WABA deshabilitada'
        WABA_VIOLATION = 'waba_violation', 'Infracción de políticas en la WABA'
        WABA_REINSTATED = 'waba_reinstated', 'WABA rehabilitada'
        WABA_REVIEW_PENDING = 'waba_review_pending', 'Revisión pendiente'
        WABA_REVIEW_APPROVED = 'waba_review_approved', 'Revisión aprobada'
        WABA_REVIEW_REJECTED = 'waba_review_rejected', 'Revisión rechazada'
        WABA_DELETED = 'waba_deleted', 'WABA eliminada o desconectada'
        ACCESS_REMOVED = 'access_removed', 'Acceso de la cuenta retirado'
        PHONE_RESTRICTED = 'phone_restricted', 'Restricción del número'
        PHONE_DELETED = 'phone_deleted', 'Número eliminado'
        PHONE_QUALITY_CHANGED = 'phone_quality_changed', 'Cambio de calidad del número'
        UNKNOWN = 'unknown', 'Evento desconocido'

    class Outcome(models.TextChoices):
        APPLIED = 'applied', 'Aplicado'
        RECORDED = 'recorded', 'Registrado sin efecto'
        STALE = 'stale', 'Atrasado o de una conexión anterior'
        MISMATCH = 'mismatch', 'No corresponde a esta conexión'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(YCloudConnection, related_name='events', on_delete=models.PROTECT)
    provider_event_id = models.CharField(max_length=128)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    detail_code = models.CharField(max_length=64, blank=True, default='')
    waba_id = models.CharField(max_length=32)
    phone_number_id = models.CharField(max_length=32, blank=True, default='')
    occurred_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    outcome = models.CharField(max_length=16, choices=Outcome.choices)
    effect = models.CharField(max_length=48, blank=True, default='')

    class Meta:
        ordering = ['-received_at']
        constraints = [
            models.UniqueConstraint(fields=['connection', 'provider_event_id'], name='ycloud_event_once_per_connection'),
            models.CheckConstraint(
                check=Q(outcome__in=['applied', 'recorded', 'stale', 'mismatch']), name='ycloud_event_outcome_valid',
            ),
            models.CheckConstraint(
                check=Q(kind__in=[
                    'waba_restricted', 'waba_disabled', 'waba_violation', 'waba_reinstated', 'waba_review_pending',
                    'waba_review_approved', 'waba_review_rejected', 'waba_deleted', 'access_removed',
                    'phone_restricted', 'phone_deleted', 'phone_quality_changed', 'unknown',
                ]),
                name='ycloud_event_kind_valid',
            ),
        ]

    def __str__(self) -> str:
        return f'YCloudConnectionEvent {self.pk} ({self.kind}, {self.outcome})'


class AgentCapabilityAttestation(models.Model):
    """YC-1: capacidad del agente ATESTIGUADA por administración, nunca
    declarada por el bot ni por el comercio.

    Se ata a UNA credencial HMAC (`AgentCredential`): solo las solicitudes
    firmadas con esa clave cuentan con la capacidad, así que un despliegue
    anterior con otra clave no la hereda. Rotar la credencial del agente exige
    atestiguar de nuevo. `contract_version` debe estar entre las versiones que
    Mi Rubro admite (`WHATSAPP_YCLOUD_ECHO_CONTRACTS`, vacío por defecto: en
    YC-1 no hay ninguna y no se puede registrar ninguna atestación).
    """

    class Capability(models.TextChoices):
        YCLOUD_ECHO_HANDLING = 'ycloud_echo_handling', 'Manejo de echoes de coexistencia (YCloud)'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent_instance = models.ForeignKey(AgentInstance, related_name='capability_attestations', on_delete=models.PROTECT)
    credential = models.ForeignKey(AgentCredential, related_name='capability_attestations', on_delete=models.PROTECT)
    capability = models.CharField(max_length=32, choices=Capability.choices)
    contract_version = models.PositiveSmallIntegerField()
    build_ref = models.CharField(max_length=120)
    attested_by = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='+', null=True, on_delete=models.SET_NULL)
    attested_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='+', null=True, blank=True, on_delete=models.SET_NULL,
    )

    class Meta:
        ordering = ['-attested_at']
        constraints = [
            models.CheckConstraint(check=Q(capability__in=['ycloud_echo_handling']), name='agent_capability_valid'),
            models.CheckConstraint(check=Q(contract_version__gt=0), name='agent_capability_contract_positive'),
            models.CheckConstraint(check=Q(build_ref__regex=BUILD_REF_REGEX), name='agent_capability_build_ref_format'),
            models.UniqueConstraint(
                fields=['credential', 'capability'], condition=Q(revoked_at__isnull=True),
                name='agent_capability_one_active_per_credential',
            ),
        ]

    def save(self, *args, **kwargs):
        credential_instance = (
            AgentCredential.objects.filter(pk=self.credential_id).values_list('agent_instance_id', flat=True).first()
        )
        if credential_instance != self.agent_instance_id:
            raise ValidationError('La credencial pertenece a otra instancia del agente.')
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        state = 'revoked' if self.revoked_at else 'active'
        return f'AgentCapabilityAttestation {self.capability} v{self.contract_version} ({state})'
