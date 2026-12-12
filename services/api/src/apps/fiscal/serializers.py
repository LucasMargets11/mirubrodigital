from __future__ import annotations

from rest_framework import serializers

from .constants import PAYMENT_CONDITION_CHOICES
from .models import ElectronicVoucher, FiscalPointOfSale, FiscalSettings, ProductFiscalData
from .rules import is_valid_cuit, only_digits


class FiscalSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = FiscalSettings
        fields = [
            'enabled', 'provider', 'environment', 'issuer_cuit', 'class_a_authorization',
            'prices_include_vat', 'activity', 'accounting_group', 'issuer_province_code',
            'consumer_identification_threshold', 'updated_at',
        ]
        read_only_fields = ['provider', 'updated_at']

    def validate_issuer_cuit(self, value: str) -> str:
        if value in ('', None):
            return ''
        if not is_valid_cuit(value):
            raise serializers.ValidationError('CUIT inválido.')
        return only_digits(value)

    def validate_consumer_identification_threshold(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError('El tope debe ser positivo.')
        return value


class FiscalPointOfSaleSerializer(serializers.ModelSerializer):
    has_credentials = serializers.BooleanField(read_only=True)

    class Meta:
        model = FiscalPointOfSale
        fields = ['id', 'number', 'is_active', 'has_credentials', 'credentials_updated_at']
        read_only_fields = ['id', 'has_credentials', 'credentials_updated_at']

    def validate_number(self, value: int) -> int:
        if not 1 <= value <= 99999:
            raise serializers.ValidationError('El punto de venta va de 1 a 99999.')
        business = self.context['business']
        qs = FiscalPointOfSale.objects.filter(business=business, number=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('Ese punto de venta ya existe en el negocio.')
        return value


class CredentialsInputSerializer(serializers.Serializer):
    """Solo escritura: los valores nunca se devuelven."""
    apitoken = serializers.CharField(write_only=True, trim_whitespace=True, max_length=255)
    apikey = serializers.CharField(write_only=True, trim_whitespace=True, max_length=255)
    usertoken = serializers.CharField(write_only=True, trim_whitespace=True, max_length=255)


class ProductFiscalDataSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductFiscalData
        fields = ['product', 'vat_rate', 'unit_code', 'updated_at']
        read_only_fields = ['product', 'updated_at']


class PrepareInvoiceSerializer(serializers.Serializer):
    payment_condition = serializers.ChoiceField(choices=PAYMENT_CONDITION_CHOICES)
    point_of_sale_id = serializers.IntegerField(required=False, allow_null=True)


class DevAuthorizationInputSerializer(serializers.Serializer):
    """Las cuatro confirmaciones son obligatorias y deben ser `true`: las
    declara la persona después de revisar el panel del proveedor."""
    request_sha256 = serializers.RegexField(r'^[0-9a-f]{64}$')
    plan_api_dev_confirmed = serializers.BooleanField()
    arca_not_linked_confirmed = serializers.BooleanField()
    responsable_inscripto_confirmed = serializers.BooleanField()
    billing_scope_confirmed = serializers.BooleanField()
    note = serializers.CharField(required=False, allow_blank=True, max_length=500)

    def validate(self, attrs):
        missing = [k for k in ('plan_api_dev_confirmed', 'arca_not_linked_confirmed',
                               'responsable_inscripto_confirmed', 'billing_scope_confirmed') if not attrs.get(k)]
        if missing:
            raise serializers.ValidationError({k: 'Confirmación obligatoria.' for k in missing})
        return attrs


class DevEmissionRequestInputSerializer(serializers.Serializer):
    authorization_id = serializers.UUIDField()


class ElectronicVoucherSerializer(serializers.ModelSerializer):
    point_of_sale_number = serializers.IntegerField(source='point_of_sale.number', read_only=True, default=None)

    class Meta:
        model = ElectronicVoucher
        fields = [
            'id', 'sale', 'kind', 'voucher_type', 'status', 'point_of_sale_number', 'external_reference',
            'number', 'cae', 'cae_due_date', 'payment_condition', 'net_total', 'vat_total', 'total',
            'sale_total', 'total_difference', 'created_at',
        ]
        read_only_fields = fields


class ElectronicVoucherDetailSerializer(ElectronicVoucherSerializer):
    class Meta(ElectronicVoucherSerializer.Meta):
        fields = ElectronicVoucherSerializer.Meta.fields + ['snapshot']
        read_only_fields = fields
