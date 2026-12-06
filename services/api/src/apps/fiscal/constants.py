"""Tablas de TusFacturasAPP usadas por la preparación del comprobante.

Fuente: developers.tusfacturas.app, `parametros/tablas-de-referencia` y
`referencia-api-afip-arca` (leídas el 2026-12-05). Ver
docs/gestion-comercial/fiscal/DISENO_TUSFACTURAS_ARCA.md §2.
"""
from __future__ import annotations

from decimal import Decimal

PROVIDER_TUSFACTURAS = 'tusfacturas'

# Alícuotas de IVA admitidas por el proveedor (campo `alicuota`, texto).
VAT_RATE_CHOICES = [
    ('27', '27 %'),
    ('21', '21 %'),
    ('10.5', '10,5 %'),
    ('0', '0 %'),
    ('-1', 'Exento'),
    ('-2', 'No gravado'),
]
# Tasa aritmética de cada alícuota; exento y no gravado no llevan IVA.
VAT_RATE_FACTORS: dict[str, Decimal] = {
    '27': Decimal('0.27'),
    '21': Decimal('0.21'),
    '10.5': Decimal('0.105'),
    '0': Decimal('0'),
    '-1': Decimal('0'),
    '-2': Decimal('0'),
}

# Unidades de medida (`unidad_medida`). Se ofrecen las de la tabla aplicables a
# productos (se omiten las farmacéuticas, 95 anulación y 97 seña). No
# hay valor por defecto en Mi Rubro (el proveedor usa 7 si se omite, pero el
# diseño exige cargarla explícitamente).
UNIT_CHOICES = [
    (1, 'Kilogramos'), (2, 'Metros'), (3, 'Metros cuadrados'), (4, 'Metros cúbicos'),
    (5, 'Litros'), (6, '1000 kWh'), (7, 'Unidades'), (8, 'Pares'), (9, 'Docenas'),
    (10, 'Quilates'), (11, 'Millares'), (14, 'Gramos'), (15, 'Milímetros'),
    (16, 'Milímetros cúbicos'), (17, 'Kilómetros'), (18, 'Hectolitros'), (20, 'Centímetros'),
    (25, 'Juego, paquete o mazo de naipes'), (27, 'Centímetros cúbicos'), (29, 'Toneladas'),
    (30, 'Decámetros cúbicos'), (31, 'Hectómetros cúbicos'), (32, 'Kilómetros cúbicos'),
    (33, 'Microgramos'), (34, 'Nanogramos'), (35, 'Picogramos'), (41, 'Miligramos'),
    (47, 'Mililitros'), (54, 'Gruesa'), (61, 'Kilogramo bruto'), (96, 'Packs'),
    (98, 'Otras unidades'),
]

# Provincias (`provincia`). 25 «Otro» y 26 «-» no se ofrecen: no identifican
# una jurisdicción y no se infieren.
PROVINCE_CODES: dict[str, int] = {
    'CIUDAD AUTONOMA DE BUENOS AIRES': 1,
    'BUENOS AIRES': 2,
    'CATAMARCA': 3,
    'CHACO': 4,
    'CHUBUT': 5,
    'CORDOBA': 6,
    'CORRIENTES': 7,
    'ENTRE RIOS': 8,
    'FORMOSA': 9,
    'JUJUY': 10,
    'LA PAMPA': 11,
    'LA RIOJA': 12,
    'MENDOZA': 13,
    'MISIONES': 14,
    'NEUQUEN': 15,
    'RIO NEGRO': 16,
    'SALTA': 17,
    'SAN JUAN': 18,
    'SAN LUIS': 19,
    'SANTA CRUZ': 20,
    'SANTA FE': 21,
    'SANTIAGO DEL ESTERO': 22,
    'TIERRA DEL FUEGO': 23,
    'TUCUMAN': 24,
}
PROVINCE_CHOICES = [(code, name.title()) for name, code in PROVINCE_CODES.items()]

# Condición de pago (`condicion_pago`). 214 «Otra» exige texto libre y no se
# ofrece en F1.
PAYMENT_CONDITION_CHOICES = [
    (201, 'Contado'), (202, '30 días'), (203, '60 días'), (204, '90 días'),
    (205, 'Cuenta corriente'), (206, '10 días'), (207, '15 días'), (208, '45 días'),
    (209, '20 días'), (210, 'Transferencia bancaria'), (211, 'Tarjeta de crédito'),
    (212, 'Tarjeta de débito'), (213, '5 días'), (215, 'Otros medios de pago electrónico'),
    (216, 'MercadoPago'), (217, 'Payway'),
]
PAYMENT_CONDITION_CODES = {code for code, _ in PAYMENT_CONDITION_CHOICES}

MAX_ITEMS_PER_VOUCHER = 130
UNIT_PRICE_DECIMALS = Decimal('0.001')
CENT = Decimal('0.01')
# Diferencia admitida entre el total recalculado y Sale.total: hasta este
# valor se registra un aviso; por encima, se bloquea.
MAX_SALE_TOTAL_DIFFERENCE = Decimal('0.01')

# Preguntas al proveedor sin respuesta (docs/gestion-comercial/fiscal/
# PREGUNTAS_PROVEEDOR_TUSFACTURAS.md, P01–P20). No se supone su respuesta. La
# preparación las registra en la copia; la emisión (F2) exige que esté vacía.
# Cada respuesta escrita se registra en ese documento y se quita de aquí.
PROVIDER_CONFIRMATIONS_PENDING: tuple[tuple[str, str], ...] = (
    ('instant_external_reference', 'P01: si la emisión instantánea guarda «external_reference» y se puede consultar.'),
    ('duplicate_and_non_emission', 'P02: envíos duplicados y criterio concluyente de no emisión.'),
    ('test_environment', 'P03: comportamiento del plan API DEV (ARCA, CAE, CUIT de prueba, límites).'),
    ('credential_scope', 'P04: varios CUIT por espacio, alcance y restricción de las credenciales.'),
    ('consult_fields', 'P05: campos que devuelven las consultas para verificar un comprobante.'),
    ('c_item_vat_rate', 'P06: valor de «alicuota» en los ítems de Factura C.'),
    ('anonymous_receiver', 'P07: datos del consumidor final sin documento.'),
    ('product_period', 'P08: si «periodo_facturado» se omite en facturas solo de productos.'),
    ('global_discount', 'P09: aplicación y redondeo de «bonificacion» global y por ítem.'),
    ('unit_price_decimals', 'P10: decimales del precio unitario.'),
    ('numbering_type', 'P11: «tipo» en numeración y número siguiente.'),
    ('class_a_legend_trigger', 'P12: qué dispara la leyenda de la Ley 27.618 en la factura A.'),
    ('due_date', 'P13: significado de «comprobante.vencimiento» (vencimiento de pago).'),
    ('issue_date_range', 'P14: rango de fecha admitido para productos.'),
    ('surcharge_representation', 'P15: cómo se informa un recargo.'),
    ('rate_limits_timeouts', 'P16: límites de solicitudes, tiempos de espera y mantenimiento.'),
    ('error_catalog', 'P17: catálogo de errores y rechazo frente a falla transitoria.'),
    ('credit_note_deadline', 'P18: plazo y alcance de las notas de crédito.'),
    ('arca_outage_case', 'P19: comprobante existente en ARCA y no en el proveedor.'),
    ('pdf_storage', 'P20: plazo para regenerar el PDF.'),
)
