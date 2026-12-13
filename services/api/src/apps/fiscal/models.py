"""Modelos de la facturación electrónica (F1: base sin emisión).

Ver docs/gestion-comercial/fiscal/DISENO_TUSFACTURAS_ARCA.md §4–§5 y §11.
"""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from .constants import (
    PAYMENT_CONDITION_CHOICES,
    PROVIDER_TUSFACTURAS,
    PROVINCE_CHOICES,
    UNIT_CHOICES,
    VAT_RATE_CHOICES,
)
from .crypto import decrypt_credentials, encrypt_credentials

CREDENTIAL_FIELDS = ('apitoken', 'apikey', 'usertoken')


class FiscalSettings(models.Model):
    """Configuración fiscal del negocio. Apagada y sin valores asumidos."""

    class Environment(models.TextChoices):
        DEV = 'dev', 'Pruebas (API DEV)'
        PROD = 'prod', 'Producción'

    class ClassAAuthorization(models.TextChoices):
        NOT_SET = '', 'Sin declarar'
        PLAIN = 'plain', 'A'
        CBU = 'cbu', 'A con leyenda «Pago en CBU informada»'
        RETENTION = 'retention', 'A con leyenda «Operación sujeta a retención»'
        NONE = 'none', 'Sin autorización para clase A'

    business = models.OneToOneField(
        'business.Business', related_name='fiscal_settings', on_delete=models.CASCADE, primary_key=True,
    )
    enabled = models.BooleanField(default=False)
    provider = models.CharField(max_length=32, default=PROVIDER_TUSFACTURAS, editable=False)
    environment = models.CharField(max_length=8, choices=Environment.choices, blank=True)
    # Copia del CUIT del emisor (11 dígitos) contra la que se compara el
    # perfil de facturación del negocio antes de usar el punto de venta.
    issuer_cuit = models.CharField(max_length=11, blank=True)
    class_a_authorization = models.CharField(
        max_length=16, choices=ClassAAuthorization.choices, blank=True, default=ClassAAuthorization.NOT_SET,
    )
    # None = pendiente de confirmar con el comercio. Sin valor por defecto.
    prices_include_vat = models.BooleanField(null=True, blank=True)
    activity = models.CharField(max_length=255, blank=True, help_text='Rubro (no se imprime).')
    accounting_group = models.CharField(max_length=255, blank=True, help_text='Grupo contable (no se imprime).')
    issuer_province_code = models.PositiveSmallIntegerField(choices=PROVINCE_CHOICES, null=True, blank=True)
    # Importe desde el cual el consumidor final debe identificarse. Sin valor:
    # no se prepara ninguna factura a consumidor final sin documento.
    consumer_identification_threshold = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f'Configuración fiscal · {self.business_id}'


class FiscalPointOfSale(models.Model):
    class BillingScope(models.TextChoices):
        # Configuración del CUIT + PDV en el panel del proveedor. Sin declarar se
        # trata como «productos y servicios»: se envía el período facturado.
        UNDECLARED = '', 'Sin declarar'
        PRODUCTS = 'products', 'Productos'
        PRODUCTS_SERVICES = 'products_services', 'Productos y servicios'
        SERVICES = 'services', 'Servicios'

    business = models.ForeignKey('business.Business', related_name='fiscal_points_of_sale', on_delete=models.CASCADE)
    number = models.PositiveIntegerField()
    is_active = models.BooleanField(default=True)
    billing_scope = models.CharField(max_length=24, choices=BillingScope.choices, blank=True, default='')
    # Credenciales cifradas (JSON con apitoken/apikey/usertoken). Nunca se
    # exponen por la API ni se descifran al leer la fila.
    credentials_ciphertext = models.TextField(blank=True, default='', editable=False)
    credentials_updated_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['number']
        constraints = [
            models.UniqueConstraint(fields=['business', 'number'], name='fiscal_pos_business_number_unique'),
            models.CheckConstraint(check=Q(number__gte=1) & Q(number__lte=99999), name='fiscal_pos_number_range'),
        ]

    def __str__(self) -> str:
        return f'PV {self.number:05d} · {self.business_id}'

    def __repr__(self) -> str:  # sin credenciales
        return f'<FiscalPointOfSale business={self.business_id} number={self.number}>'

    @property
    def has_credentials(self) -> bool:
        return bool(self.credentials_ciphertext)

    def set_credentials(self, values: dict[str, str]) -> None:
        """Cifra y guarda. Falla (FiscalCredentialsError) sin clave válida."""
        from django.utils import timezone

        clean = {name: str(values.get(name) or '').strip() for name in CREDENTIAL_FIELDS}
        missing = [name for name, value in clean.items() if not value]
        if missing:
            raise ValueError(f'Faltan credenciales: {", ".join(missing)}.')
        self.credentials_ciphertext = encrypt_credentials(clean)
        self.credentials_updated_at = timezone.now()
        self.save(update_fields=['credentials_ciphertext', 'credentials_updated_at', 'updated_at'])

    def get_credentials(self) -> dict[str, str]:
        """Descifra para usar en una llamada. Falla sin clave válida."""
        return decrypt_credentials(self.credentials_ciphertext)


class ProductFiscalData(models.Model):
    """Alícuota y unidad de un producto. Se cargan explícitamente: no se
    crean para productos existentes ni importados y no tienen defaults."""

    product = models.OneToOneField(
        'catalog.Product', related_name='fiscal_data', on_delete=models.CASCADE, primary_key=True,
    )
    business = models.ForeignKey('business.Business', related_name='product_fiscal_data', on_delete=models.CASCADE)
    vat_rate = models.CharField(max_length=8, choices=VAT_RATE_CHOICES, blank=True, default='')
    unit_code = models.PositiveSmallIntegerField(choices=UNIT_CHOICES, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='+', null=True, blank=True, on_delete=models.SET_NULL,
    )

    class Meta:
        indexes = [models.Index(fields=['business'])]


class ElectronicVoucher(models.Model):
    class Kind(models.TextChoices):
        INVOICE = 'invoice', 'Factura'
        CREDIT_NOTE = 'credit_note', 'Nota de crédito'

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Preparado'
        DISCARDED = 'discarded', 'Descartado'
        SENDING = 'sending', 'Enviando'
        QUEUED = 'queued', 'En cola del proveedor'
        ISSUED = 'issued', 'Emitido'
        REJECTED = 'rejected', 'Rechazado'
        UNCERTAIN = 'uncertain', 'Resultado incierto'
        REVIEW = 'review', 'En revisión manual'
        NOT_ISSUED = 'not_issued', 'No emitido (confirmado)'

    # Estados que ocupan el punto de venta: mientras exista uno, no se puede
    # enviar otro comprobante por ese punto de venta (§5.1).
    PENDING_RESOLUTION = (Status.SENDING, Status.QUEUED, Status.UNCERTAIN, Status.REVIEW)
    # Estados que impiden preparar otra factura para la misma venta.
    ACTIVE_INVOICE = (
        Status.DRAFT, Status.SENDING, Status.QUEUED, Status.UNCERTAIN, Status.REVIEW, Status.ISSUED,
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='electronic_vouchers', on_delete=models.CASCADE)
    sale = models.ForeignKey('sales.Sale', related_name='electronic_vouchers', on_delete=models.PROTECT)
    point_of_sale = models.ForeignKey(
        FiscalPointOfSale, related_name='vouchers', null=True, blank=True, on_delete=models.PROTECT,
    )
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.INVOICE)
    voucher_type = models.CharField(max_length=32)
    associated_voucher = models.ForeignKey(
        'self', related_name='credit_notes', null=True, blank=True, on_delete=models.PROTECT,
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    external_reference = models.CharField(max_length=64, unique=True)
    number = models.PositiveIntegerField(null=True, blank=True)
    cae = models.CharField(max_length=32, blank=True)
    cae_due_date = models.DateField(null=True, blank=True)
    class FiscalValidity(models.TextChoices):
        NONE = '', 'Sin resultado fiscal'
        SIMULATED = 'simulated', 'Simulado (API DEV): sin validez fiscal'
        VALID = 'valid', 'Con CAE de ARCA'

    # Envío (F2). El ambiente se fija al pasar a `sending` y toda conciliación
    # posterior exige el mismo ambiente (§5.3). `dispatch_count` cuenta envíos
    # reales; F2 no reenvía: nunca supera 1.
    dispatch_environment = models.CharField(max_length=8, blank=True, default='')
    dispatch_count = models.PositiveSmallIntegerField(default=0)
    last_dispatch_at = models.DateTimeField(null=True, blank=True)
    fiscal_validity = models.CharField(max_length=16, choices=FiscalValidity.choices, blank=True, default='')
    # Un borrador descartado se conserva: motivo, cuándo y, si lo hay, el que lo reemplazó.
    discard_reason = models.CharField(max_length=255, blank=True, default='')
    discarded_at = models.DateTimeField(null=True, blank=True)
    superseded_by = models.ForeignKey(
        'self', related_name='supersedes', null=True, blank=True, on_delete=models.PROTECT,
    )
    # Conciliación (incremento 3). Automática: acotada en cantidad
    # (`auto_reconcile_count`), con espera creciente (`next_reconcile_at`); al
    # agotarse sin resolver pasa a `review`. Manual: `reconcile_requested_at`.
    # `reconcile_claimed_until` impide que dos procesos concilien a la vez.
    # Nada de esto habilita un reenvío.
    review_reason = models.CharField(max_length=64, blank=True, default='')
    auto_reconcile_count = models.PositiveSmallIntegerField(default=0)
    next_reconcile_at = models.DateTimeField(null=True, blank=True, db_index=True)
    reconcile_requested_at = models.DateTimeField(null=True, blank=True)
    reconcile_claimed_until = models.DateTimeField(null=True, blank=True)
    last_reconcile_at = models.DateTimeField(null=True, blank=True)
    payment_condition = models.PositiveSmallIntegerField(choices=PAYMENT_CONDITION_CHOICES)
    net_total = models.DecimalField(max_digits=14, decimal_places=2)
    vat_total = models.DecimalField(max_digits=14, decimal_places=2)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    sale_total = models.DecimalField(max_digits=14, decimal_places=2)
    total_difference = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # Copia de todo lo usado para preparar: emisor, receptor, ítems con
    # alícuota y unidad, cálculo y pedido (sin credenciales).
    snapshot = models.JSONField()
    sale_fingerprint = models.CharField(max_length=64)
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='+', null=True, blank=True, on_delete=models.SET_NULL,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['business', 'status']),
            models.Index(fields=['sale', 'kind']),
        ]
        constraints = [
            # Exclusión entre procesos persistida (§5.1): un solo comprobante
            # sin resolver por punto de venta, aunque la transacción que lo
            # dejó en `sending` ya se haya confirmado.
            models.UniqueConstraint(
                fields=['point_of_sale'],
                condition=Q(status__in=['sending', 'queued', 'uncertain', 'review']),
                name='fiscal_voucher_one_pending_per_pos',
            ),
            models.UniqueConstraint(
                fields=['sale'],
                condition=Q(kind='invoice', status__in=['draft', 'sending', 'queued', 'uncertain', 'review', 'issued']),
                name='fiscal_voucher_one_active_invoice_per_sale',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.voucher_type} · venta {self.sale_id} · {self.status}'


class ElectronicVoucherAttempt(models.Model):
    """Registro de cada llamada al proveedor. Solo se agrega."""

    class Operation(models.TextChoices):
        NUMBERING = 'numeracion', 'Consulta de numeración'
        ENQUEUE = 'encolar', 'Envío a la cola (nuevo_encola)'
        RECONCILE = 'conciliar', 'Consulta por external_reference'

    class Outcome(models.TextChoices):
        OK = 'ok', 'Respuesta correcta'
        PROVIDER_ERROR = 'provider_error', 'Error informado por el proveedor'
        UNVERIFIED = 'unverified', 'Sin respuesta verificable'
        NOT_FOUND = 'not_found', 'Consulta sin coincidencias'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='fiscal_attempts', on_delete=models.CASCADE)
    point_of_sale = models.ForeignKey(FiscalPointOfSale, related_name='attempts', on_delete=models.PROTECT)
    voucher = models.ForeignKey(
        ElectronicVoucher, related_name='attempts', null=True, blank=True, on_delete=models.PROTECT,
    )
    operation = models.CharField(max_length=32, choices=Operation.choices)
    environment = models.CharField(max_length=8, blank=True, default='')
    outcome = models.CharField(max_length=16, choices=Outcome.choices)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    request_redacted = models.JSONField(default=dict)
    response_body = models.JSONField(null=True, blank=True)
    error_detail = models.CharField(max_length=500, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name='+', null=True, blank=True, on_delete=models.SET_NULL,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise RuntimeError('Los intentos fiscales no se modifican.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise RuntimeError('Los intentos fiscales no se borran.')


class DevEmissionAuthorization(models.Model):
    """Autorización persistente para **una** solicitud de emisión simulada en
    API DEV. Ligada al hash del pedido revisado; se consume en la misma
    transacción que pasa el comprobante a `sending` y no se reutiliza. No
    habilita reenvíos. Las confirmaciones del panel son declaraciones del
    operador: DEBUG=True no prueba que las credenciales sean de API DEV."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='+', on_delete=models.CASCADE)
    voucher = models.OneToOneField(ElectronicVoucher, related_name='dev_authorization', on_delete=models.PROTECT)
    environment = models.CharField(max_length=8, default='dev', editable=False)
    request_sha256 = models.CharField(max_length=64)
    external_reference = models.CharField(max_length=64)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    voucher_type = models.CharField(max_length=32)
    point_of_sale_number = models.PositiveIntegerField()
    plan_api_dev_confirmed = models.BooleanField(default=False)
    arca_not_linked_confirmed = models.BooleanField(default=False)
    # Configuración del punto de venta en el panel del proveedor, declarada por
    # el operador (no hay forma de verificarla desde aquí).
    responsable_inscripto_confirmed = models.BooleanField(default=False)
    # El operador confirma que la configuración del CUIT+PDV en el panel es la
    # declarada (`billing_scope`, copiada del borrador).
    billing_scope_confirmed = models.BooleanField(default=False)
    billing_scope = models.CharField(max_length=24, blank=True, default='')
    note = models.CharField(max_length=500, blank=True)
    authorized_by = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='+', on_delete=models.PROTECT)
    authorized_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(check=Q(environment='dev'), name='fiscal_dev_authorization_dev_only'),
            models.CheckConstraint(
                check=Q(plan_api_dev_confirmed=True, arca_not_linked_confirmed=True,
                        responsable_inscripto_confirmed=True, billing_scope_confirmed=True),
                name='fiscal_dev_authorization_attested',
            ),
        ]


class DevEmissionRequest(models.Model):
    """Solicitud durable de **una** emisión simulada en API DEV (incremento 3).

    La crea el request web y la ejecuta un proceso aparte (`fiscal_dev_worker`
    o la tarea de Celery), nunca el request. El trabajo pendiente vive aquí, en
    PostgreSQL. Estados:

    - `pending`: registrada, sin tomar.
    - `processing`: tomada por un proceso (`claimed_at`).
    - `completed`: `dispatch` terminó; `result_status` es el estado del comprobante.
    - `blocked`: rechazada antes de cualquier llamada (códigos en `result_codes`).
    - `interrupted`: el proceso cayó y la llamada pudo haber salido; no se
      repite: el comprobante queda `uncertain` y se concilia.

    Solo vuelve a `pending` una solicitud tomada cuyo proceso cayó **antes** de
    confirmar `sending` (comprobante en borrador y autorización sin consumir):
    ahí es seguro que no hubo llamada.
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendiente'
        PROCESSING = 'processing', 'En proceso'
        COMPLETED = 'completed', 'Terminada'
        BLOCKED = 'blocked', 'Bloqueada (sin envío)'
        INTERRUPTED = 'interrupted', 'Interrumpida (resultado a conciliar)'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='+', on_delete=models.CASCADE)
    voucher = models.ForeignKey(ElectronicVoucher, related_name='dev_emission_requests', on_delete=models.PROTECT)
    authorization = models.ForeignKey(DevEmissionAuthorization, related_name='requests', on_delete=models.PROTECT)
    membership = models.ForeignKey(
        'accounts.Membership', related_name='+', null=True, blank=True, on_delete=models.SET_NULL,
    )
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='+', on_delete=models.PROTECT)
    idempotency_key = models.CharField(max_length=128)
    request_sha256 = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    claim_count = models.PositiveSmallIntegerField(default=0)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claimed_by = models.CharField(max_length=64, blank=True, default='')
    finished_at = models.DateTimeField(null=True, blank=True)
    result_status = models.CharField(max_length=16, blank=True, default='')
    result_codes = models.JSONField(default=list, blank=True)
    attempt = models.ForeignKey(
        ElectronicVoucherAttempt, related_name='+', null=True, blank=True, on_delete=models.PROTECT,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', 'created_at'])]
        constraints = [
            models.UniqueConstraint(fields=['business', 'idempotency_key'], name='fiscal_dev_request_idempotency'),
            # Una sola solicitud viva o con posible envío por comprobante; una
            # bloqueada (sin llamada) no cuenta.
            models.UniqueConstraint(
                fields=['voucher'], condition=~Q(status='blocked'), name='fiscal_dev_request_one_per_voucher',
            ),
            models.UniqueConstraint(
                fields=['authorization'], condition=~Q(status='blocked'), name='fiscal_dev_request_one_per_authorization',
            ),
        ]


class DevReconcileRequest(models.Model):
    """Conciliación manual pedida por una persona (auditoría).

    La pide el request web y la ejecuta el proceso aparte; queda vinculada con
    el intento que generó (`attempt`) y el intento lleva como autor a quien la
    pidió. Nunca reenvía: solo consulta por la referencia del comprobante.

    - `pending`: pedida, sin ejecutar.
    - `completed`: se consultó al proveedor; ver `attempt`.
    - `not_run`: el proceso no consultó (códigos en `result_codes`).
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendiente'
        COMPLETED = 'completed', 'Consultada'
        NOT_RUN = 'not_run', 'Sin consulta'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    business = models.ForeignKey('business.Business', related_name='+', on_delete=models.CASCADE)
    voucher = models.ForeignKey(ElectronicVoucher, related_name='reconcile_requests', on_delete=models.PROTECT)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, related_name='+', on_delete=models.PROTECT)
    requested_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    voucher_status_before = models.CharField(max_length=16, blank=True, default='')
    voucher_status_after = models.CharField(max_length=16, blank=True, default='')
    attempt = models.OneToOneField(
        ElectronicVoucherAttempt, related_name='reconcile_request', null=True, blank=True, on_delete=models.PROTECT,
    )
    finished_at = models.DateTimeField(null=True, blank=True)
    result_codes = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-requested_at']
        constraints = [
            # Una sola conciliación manual pendiente por comprobante.
            models.UniqueConstraint(
                fields=['voucher'], condition=Q(status='pending'), name='fiscal_dev_reconcile_one_pending',
            ),
        ]


class FiscalWebhookEvent(models.Model):
    """Webhook recibido, guardado antes de responder 200. Solo aviso: nunca
    cambia el estado de un comprobante (hay que conciliar)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    environment = models.CharField(max_length=8)
    dedupe_key = models.CharField(max_length=128, unique=True)
    hook_id = models.CharField(max_length=128, blank=True)
    resource = models.CharField(max_length=32, blank=True)
    event = models.CharField(max_length=32, blank=True)
    external_reference = models.CharField(max_length=255, blank=True)
    attempt_number = models.PositiveIntegerField(null=True, blank=True)
    voucher = models.ForeignKey(
        ElectronicVoucher, related_name='webhook_events', null=True, blank=True, on_delete=models.PROTECT,
    )
    payload = models.JSONField(null=True, blank=True)
    raw_excerpt = models.TextField(blank=True)
    deliveries = models.PositiveIntegerField(default=1)
    received_at = models.DateTimeField(auto_now_add=True)
    last_received_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-received_at']
        indexes = [models.Index(fields=['external_reference'])]

