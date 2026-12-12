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

# Días de cada condición de pago según la tabla del proveedor. Con 0 días el
# pago vence en la fecha del comprobante; el resto tiene plazo.
PAYMENT_CONDITION_DAYS = {
    201: 0, 202: 30, 203: 60, 204: 90, 205: 999, 206: 10, 207: 15, 208: 45,
    209: 20, 210: 0, 211: 0, 212: 0, 213: 5, 215: 0, 216: 0, 217: 0,
}

# Preguntas a TusFacturasAPP (docs/gestion-comercial/fiscal/
# PREGUNTAS_PROVEEDOR_TUSFACTURAS.md). No se supone ninguna respuesta.
#
# Categorías:
# - GENERAL: bloquea cualquier envío.
# - OPERATION: bloquea solo los borradores que incluyen esa operación
#   (`scope`); una operación ajena no exige la respuesta.
# - INTERNAL: no bloquea; Mi Rubro adoptó una regla propia y conservadora
#   (ver el documento). La respuesta solo podría relajar esa regla.
QUESTION_GENERAL = 'general'
QUESTION_OPERATION = 'operation'
QUESTION_INTERNAL = 'internal'

# Operaciones que puede incluir un borrador (ver emission_gate.draft_operations).
OP_INVOICE_C = 'invoice_c'
OP_ANONYMOUS_CONSUMER = 'anonymous_consumer'
OP_DISCOUNT = 'discount'
OP_UNIT_PRICE_3_DECIMALS = 'unit_price_3_decimals'
OP_INVOICE_A_TO_MONOTRIBUTO = 'invoice_a_to_monotributo'
OP_DEFERRED_PAYMENT = 'deferred_payment'
OP_SURCHARGE = 'surcharge'
OP_CREDIT_NOTE = 'credit_note'
OP_NUMBERING_CHECK = 'numbering_check'  # prueba de conexión; no es emisión

# (id, código, categoría, operación, descripción)
PROVIDER_QUESTIONS: tuple[tuple[str, str, str, str | None, str], ...] = (
    ('P01', 'instant_external_reference', QUESTION_GENERAL, None,
     'Si la emisión instantánea guarda «external_reference» y se puede consultar.'),
    ('P02', 'duplicate_and_non_emission', QUESTION_INTERNAL, None,
     'Criterio concluyente de no emisión. Regla propia: no existe; nunca hay reenvío. Un '
     'resultado incierto va a revisión manual y una autorización no prueba la no emisión.'),
    ('P03', 'test_environment', QUESTION_GENERAL, None,
     'Comportamiento del plan API DEV (ARCA, CAE, CUIT de prueba, límites).'),
    ('P04', 'credential_scope', QUESTION_GENERAL, None,
     'Varios CUIT por espacio, alcance y restricción de las credenciales.'),
    ('P05', 'consult_fields', QUESTION_GENERAL, None,
     'Campos que devuelven las consultas para verificar un comprobante.'),
    ('P06', 'c_item_vat_rate', QUESTION_OPERATION, OP_INVOICE_C,
     'Valor de «alicuota» en los ítems de Factura C.'),
    ('P07', 'anonymous_receiver', QUESTION_OPERATION, OP_ANONYMOUS_CONSUMER,
     'Datos del consumidor final sin documento.'),
    ('P08', 'product_period', QUESTION_GENERAL, None,
     'Si «periodo_facturado» se omite en facturas solo de productos (todas las del alcance).'),
    ('P09', 'global_discount', QUESTION_OPERATION, OP_DISCOUNT,
     'Aplicación y redondeo de «bonificacion» global y por ítem.'),
    ('P10', 'unit_price_decimals', QUESTION_OPERATION, OP_UNIT_PRICE_3_DECIMALS,
     'Si el precio unitario admite 3 decimales.'),
    ('P11', 'numbering_type', QUESTION_OPERATION, OP_NUMBERING_CHECK,
     '«tipo» en numeración y número siguiente.'),
    ('P12', 'class_a_legend_trigger', QUESTION_OPERATION, OP_INVOICE_A_TO_MONOTRIBUTO,
     'Qué dispara la leyenda de la Ley 27.618 en la factura A.'),
    ('P13', 'due_date', QUESTION_OPERATION, OP_DEFERRED_PAYMENT,
     'Significado de «comprobante.vencimiento» con condiciones de pago a plazo.'),
    ('P14', 'issue_date_range', QUESTION_INTERNAL, None,
     'Rango de fecha admitido. Regla propia: solo la fecha del día del envío.'),
    ('P15', 'surcharge_representation', QUESTION_OPERATION, OP_SURCHARGE,
     'Cómo se informa un recargo.'),
    ('P16', 'rate_limits_timeouts', QUESTION_INTERNAL, None,
     'Límites y tiempos. Regla propia: un envío a la vez por punto de venta y espera acotada.'),
    ('P17', 'error_catalog', QUESTION_INTERNAL, None,
     'Catálogo de errores. Regla propia: un «error = S» no habilita otro intento sin confirmación de no emisión (P02).'),
    ('P18', 'credit_note_deadline', QUESTION_OPERATION, OP_CREDIT_NOTE,
     'Plazo y alcance de las notas de crédito.'),
    ('P19', 'arca_outage_case', QUESTION_INTERNAL, None,
     'Comprobante en ARCA y no en el proveedor. Regla propia: revisión manual, sin recuperación automática.'),
    ('P20', 'pdf_storage', QUESTION_INTERNAL, None,
     'Plazo para regenerar el PDF. Regla propia: Mi Rubro guarda el PDF al emitir.'),
)

# Códigos con respuesta escrita registrada en el documento. Vacío: ninguna
# respondida. Agregar un código aquí exige registrar la respuesta (fecha,
# canal, texto) en PREGUNTAS_PROVEEDOR_TUSFACTURAS.md en el mismo commit.
PROVIDER_ANSWERED: frozenset[str] = frozenset({
    # 2026-12-11, documentación oficial (ver PREGUNTAS_PROVEEDOR_TUSFACTURAS.md):
    'instant_external_reference',  # P01: F2 usa nuevo_encola; EXT_REF devuelve emitidos o en cola
    'test_environment',            # P03: API DEV simula, CAE vacío, sin validaciones ARCA adicionales
    'credential_scope',            # P04: credenciales por punto de venta; consulta limitada a ese PV
    'consult_fields',              # P05: estructura de la consulta simple (sin CUIT del emisor)
    'product_period',              # P08: período opcional con config. «productos» del CUIT+PV
    # 2026-12-11, observación (numeracion real en API DEV, tipo texto) + FAQ de numeración:
    'numbering_type',              # P11
})
