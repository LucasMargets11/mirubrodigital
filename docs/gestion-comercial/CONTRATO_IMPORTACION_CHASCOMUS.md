# Contrato de importación SH → Mi Rubro (extracto técnico publicado)

> **Versión publicada y saneada.** Conserva solo las secciones que cita el código
> (`imports/sh_catalog.py` §7, `imports/sh_customers.py` §14–§15, `imports/sh_stock.py` §17–§18 e
> `imports/sh_prices.py` §19), con su numeración original. Se quitaron los datos del comercio: CUIT,
> nombres de clientes y organismos, identificadores y SKU reales, teléfonos, conteos del paquete,
> nombres de archivos de origen y rutas locales. Los ejemplos de formato son ficticios. Las secciones
> 1–6, 8–13 y 16 y la evidencia con datos reales quedan en la versión local, que no se publica; las
> referencias a esas secciones (por ejemplo §3.4, §10.2 o §16) remiten a ella.

## 7. Primer bloque implementable: **IMP-1 — trazabilidad SH y catálogo inactivo por SKU**

**Alcance**

1. Migración y modelo de trazabilidad (§5.1) y lote (§5.2).
2. Comando de servidor `import_sh_catalog --business <slug> --sqlite <ruta> [--apply]`. Sin `--apply`
   hace solo el preview; nunca escribe sin la bandera.
3. Etapa **catálogo** (§3.2): crea productos inactivos con SKU y nombre exactos, sin barras, sin
   precio ni costo aprobados y sin saldos. Registra la trazabilidad.
4. Reporte del preview y del lote: conteos por resultado y la lista de conflictos y retenidos, por
   SKU.

**Fuera de IMP-1**: clientes (IMP-2), existencias (IMP-3, cuando haya corte aprobado), barras y
categorías (cuando se aprueben), interfaz web, importador `.xlsx`, cuentas.

**Criterios de aceptación** (sobre un negocio ficticio de la base descartable, con la SQLite real
copiada; no sobre un negocio real)

1. Simulación sin `--apply`: **cero** escrituras en `catalog`, `inventory` y trazabilidad, salvo el
   lote en estado `simulated`. Todas las filas `create`, 0 errores, en un negocio vacío.
2. Apply: un producto por fila, **todos `is_active = false`**. SKU idénticos byte a byte a la fuente:
   se conservan los ceros iniciales y los espacios internos. Ninguna barra escrita.
3. Dos SKU distintos con el mismo nombre quedan como **dos** productos. Ninguna fila se resuelve
   por nombre.
4. Los discontinuados quedan inactivos y su trazabilidad tiene
   `estado_catalogo = history_only_discontinued_confirmed`.
5. Ningún `ProductStock` ni `StockMovement` nuevo. Ningún `reserved_quantity` tocado.
6. Repetir el mismo apply: todas `noop`, cero escrituras de producto y cero productos nuevos.
7. Un producto con SKU igual creado a mano antes y sin trazabilidad → `conflict`. No se vincula, no se
   modifica y no se crea un duplicado. El resto del lote sigue sin aplicarse si hay conflictos: todo o
   nada.
8. Cambiar el nombre de una fila en una copia de la SQLite → `changed` (bloquea). El producto no
   cambia sin aprobación.
9. Aislamiento: el comando con el slug de otro negocio no ve ni toca los productos del primero.
10. Las existencias de la base de preparación no se leen en IMP-1 (prueba: renombrar las tablas
    `stock_historico_*` en la copia no cambia el resultado).
11. Pruebas automatizadas focalizadas de lo anterior (datos ficticios con los casos extremos:
    nombres repetidos, ceros iniciales, discontinuados y SKU con espacios), más la verificación manual del
    listado de Productos (con «inactivos») en la pantalla.

**Siguientes bloques**

| Bloque | Contenido | Condición para empezar |
|---|---|---|
| **IMP-2** | Clientes con la trazabilidad de §3.3 y criterios análogos: documentos vacíos, nombres repetidos sin fusionar, perfiles con dos fichas. Los perfiles con CUIT compartido entran solo con una forma aprobada de representarlos | Decisión sobre `type` y `tax_condition`; antecedente documental para los CUIT compartidos |
| **IMP-3** | Existencias por ubicación (§3.4) | **Implementado (§18).** El corte aprobado por ubicación y las unidades de colorantes confirmadas son condición de la **carga real**, no del desarrollo (§18.1) |

---

## 14. IMP-2 — diseño de la importación de clientes (implementado: ver §15)

### 14.1 Alcance

**Entra**

- `clientes_candidatos` → `customers.Customer`.
- `vinculos_clientes_sh` → trazabilidad de fichas.

Del Local, una sola vez [R], al negocio destino.

**No entra**

- `cuentas_por_conciliar` (cuentas y saldos);
- cuenta corriente y ARCA;
- consentimientos de contacto (`CustomerContactPreferences`);
- recordatorios, notas de cliente, vínculos con turnos o ventas;
- los perfiles con CUIT compartido (retenidos, §14.6).

### 14.2 Lo que ya existe y se reutiliza (revisado hoy [L])

| Pieza | Estado | Uso en IMP-2 |
|---|---|---|
| `ImportBatch` | Existe (IMP-1) | `stage='customers'`, `source_db='local'`. Mismas huellas, modos, estados, conteos y `issues` |
| `ExternalSourceRecord` | Existe, con `entity='product'` y FK `product` | Agregar `entity='customer'` y `entity='customer_card'`, y la FK `customer` (nullable, `PROTECT`). **Migración `imports/0002`**. Las dos restricciones únicas actuales ya sirven por entidad |
| Comando y lector | Patrón de `import_sh_catalog` | Comando nuevo `import_sh_customers`: misma simulación por defecto, `--apply` + `--confirm-database`, `--accept-new-file` y `--report` |
| Lock por negocio, todo o nada, lote `failed` ante un error | Existe | Igual |

### 14.3 Modelo, formulario y consumidores revisados

| Campo | Modelo hoy | Formulario web | Consumidores |
|---|---|---|---|
| `type` | `CharField(choices=individual/company, default=individual)`, **sin valor «desconocido»** | Selector «Persona/Empresa»; precarga `individual` | Solo serializer y formulario. Ningún cálculo, factura ni reporte del backend lo lee (búsqueda de `customer.type`, `CustomerType`, `get_type_display`). El «tipo de cliente» del POS es otro concepto (consumidor final o registrado) y no lee este campo |
| `tax_condition` | `CharField(blank=True, default='')`. **`''` ya existe** | Opción «Sin condición» (`''`). Al crear se precarga «Consumidor Final» | Solo serializer y formulario (más una semilla de datos de prueba) |
| `doc_type` / `doc_number` | Texto; único (negocio, tipo, número) cuando ambos tienen valor | «Sin documento» disponible | Validación de unicidad en el serializer |
| `phone` | Texto (64) | Libre | **Turnos** vincula turnos ↔ clientes por teléfono normalizado (`customers/phone.py`, de 6 a 15 dígitos, solo `+`, dígitos, espacios, `-`, `(`, `)` y `.`). El botón de WhatsApp de la ficha lo usa |
| `email` | `EmailField` | Libre | Único por negocio (serializer). Los envíos automáticos exigen consentimiento ligado al destino (07D.1): sin preferencias no se envía nada |
| `tags` | JSON (lista) | No editable | **Se muestran en la ficha** (`clientes/[id]/customer-detail-client.tsx:121`) |
| Preferencias de contacto | Fila aparte; **no se crea sola** (sin fila = valores por defecto, sin canales automáticos) | — | El importador no crea filas |

**Cambio mínimo propuesto para «tipo desconocido»**

- Permitir `type = ''` («Sin informar») en `Customer`:
  - `blank=True` y la opción en `choices`;
  - una migración que solo modifica la definición del campo, sin datos;
  - la opción «Sin informar» en el selector del formulario;
  - `''` en la unión de tipos TypeScript.
- El default de las altas manuales sigue siendo `individual`.
- Ningún consumidor del backend se rompe, porque ninguno lo interpreta.

**Condición fiscal desconocida**: se usa `''`, que ya existe. No hace falta tocar el modelo.

**Alternativas descartadas**

- Importar `individual` y anotar en una etiqueta que es supuesto: el campo mostraría un dato
  inventado.
- Un campo nuevo «tipo informado sí/no»: más estado para el mismo fin.

### 14.4 Mapeo definitivo (reemplaza §3.3 donde difiere)

| Origen | Destino | Regla | Si está pendiente |
|---|---|---|---|
| `nombre` | `name` | Texto exacto | — (nunca vacío [D]) |
| — | `type` | `''` (Sin informar) | No se infiere del CUIT |
| — | `tax_condition` | `''` | No se infiere |
| `tipo_documento_propuesto` + `documento_para_revision` | `doc_type` + `doc_number` | Texto exacto (se conservan los ceros iniciales). Solo con `estado_documento = candidate_not_identity_validated` | `hold_missing_value_or_unmapped_type`: documento **vacío** + etiqueta «SH: documento pendiente». El motivo queda en la traza |
| `telefono_propuesto` + `estado_telefono` | `phone` | Solo `source_text_preserved` **que normaliza** con la regla de Turnos | No se escribe en `phone`, se conserva en la traza y la ficha lleva el aviso de teléfono a revisar. Incluye los textos con varios números o con texto libre, los de dos campos de origen, los de varios fijos y los de pocos dígitos. Motivo: un teléfono con varios números rompe el vínculo por teléfono de Turnos y el botón de WhatsApp |
| `correo_propuesto` + `estado_correo` | `email` | Los `source_basic_format_candidate…`, exactos | `hold_invalid_basic_format…`: no se escribe; aviso de email a revisar. No se crean preferencias ni consentimientos |
| `direccion_propuesta` | `address_line` = `Domicilio` + `' '` + `Domicilio_Numero` (sin espacio sobrante si falta uno); `city`; `postal_code` | Texto exacto | `province` y `country` vacíos (no vienen). Sin localidad: `city` vacío |
| `id_sh`, `codigo_sh`, `clave_trabajo` + la fila completa | `ExternalSourceRecord(entity='customer', source_id=id_sh, source_code=codigo_sh)` | Texto | — |
| `vinculos_clientes_sh` | `ExternalSourceRecord(entity='customer_card', source_id=id_ficha_sh, source_code=codigo_ficha_sh, customer=…)` | Una por ficha | — |
| — | `is_active` | `true` (un cliente no vende ni cobra solo) | — |

**Etiquetas** (`tags`): solo marcan un **estado de revisión** de datos del origen, con el prefijo
`SH:`. No son datos inventados, y la ficha ya las muestra. Si se prefiere no usarlas, el motivo queda
igual en la traza (pregunta Q3).

**Dato de origen con un carácter dañado**: si un teléfono trae un carácter de reemplazo, queda entre
los que no se escriben, y no se corrige.

### 14.5 Perfiles con el mismo nombre y unificaciones ya hechas

- Nombres repetidos: **un cliente por perfil**. El nombre nunca es clave.
- Las unificaciones ya hechas en la limpieza del origen se conservan tal cual: **un** cliente con
  **dos** registros `customer_card`.
- Los perfiles retenidos (§14.6) no generan cliente ni fichas.

### 14.6 Perfiles con CUIT compartido

- Varios perfiles de organismos comparten un mismo CUIT.
- **Quedan retenidos completos**: no se crean, no se fusionan y no se crean con documento vacío. El
  lote los informa como `held` en cada corrida. Es un estado que no bloquea y no cuenta como `missing`.
- Se incorporan solo cuando un antecedente aprobado diga cómo representarlos. Hasta entonces,
  un documento vacío **no** es una solución.

### 14.7 Conflictos con clientes preexistentes, repetición y ediciones posteriores

**Clasificación por fila**: misma lógica que IMP-1, con las claves de identidad de un cliente.

| Estado | Cuándo | ¿Bloquea? |
|---|---|---|
| `create` | Sin vínculo y sin coincidencias de identidad | No |
| `noop` | Vínculo con el mismo contenido (no se compara con el cliente actual: las ediciones hechas en Mi Rubro se conservan) | No |
| `held` | Retenido por regla (§14.6) | No |
| `changed` | Vínculo con contenido distinto | Sí |
| `missing` | Ficha ya importada que no está en el archivo | Sí |
| `conflict_document` | Cliente sin vínculo con el mismo (tipo, número) | Sí |
| `conflict_email` | Cliente sin vínculo con el mismo email (sin distinguir mayúsculas) | Sí |
| `conflict_phone` | Cliente activo sin vínculo con la misma clave de teléfono normalizada (dos clientes con el mismo número anulan el vínculo automático de Turnos) | Sí |
| `same_name` | Cliente sin vínculo con el mismo nombre | **No**: solo se informa (los nombres se repiten legítimamente) |
| `error` | Formato: `id_sh` no entero, nombre vacío, estado desconocido, JSON de dirección inválido, documento o teléfono repetido dentro del archivo | Sí |

- Un conflicto **nunca** vincula ni modifica el cliente existente. Se resuelve a mano, fuera del lote.
- Repetir el mismo archivo da `noop`. Un archivo con otro contenido exige `--accept-new-file`, y
  `changed`/`missing` siguen bloqueando.
- El estado de `held` no se cambia hasta tener una regla aprobada.

### 14.8 Criterios de aceptación de IMP-2

1. Simulación sin escrituras (salvo el lote).
2. Aplicación en un negocio vacío de la base descartable: un cliente por perfil, una `customer_card`
   por ficha y los retenidos como `held`; 0 filas de preferencias de contacto, 0 recordatorios y 0
   notas.
3. Los nombres repetidos quedan separados; las unificaciones quedan con sus dos fichas.
4. Documentos exactos, incluidos los ceros iniciales. Los pendientes, vacíos y con su aviso. Los
   CUIT compartidos, ausentes.
5. `type = ''` y `tax_condition = ''` en todos los importados. El formulario muestra «Sin informar» y
   «Sin condición» sin cambiarlos al guardar otra cosa.
6. Teléfonos normalizables escritos y el resto retenidos con su aviso. Un turno ficticio con un número
   escrito queda vinculado al cliente importado; con un número retenido, no se vincula.
7. Repetir → `noop`. Editar un cliente importado y repetir → la edición se conserva.
8. Un cliente preexistente con el mismo documento, email o teléfono → conflicto, sin escrituras.
9. Una falla simulada a mitad de la carga revierte todo.
10. Las tablas de cuentas no se leen (prueba análoga al criterio 10).

### 14.9 Decisiones técnicas tomadas

- Los clientes van al negocio destino, con trazabilidad por perfil y por ficha.
- Teléfono y email solo cuando el origen los da como candidatos utilizables.
- El estado de revisión queda en la traza y, visible, en las etiquetas.
- Todo o nada.
- No se crea ningún consentimiento.

### 14.10 Fuera de IMP-2

Cuentas y saldos (P10), cuenta corriente (C2), ARCA, consentimientos de comunicación, la limpieza de
datos (ya hecha), el cobro de pedidos (P14) y el importador `.xlsx` (P13).

### 14.11 Preguntas de IMP-2 (respondidas el 2026-11-20)

| # | Pregunta | Decisión |
|---|---|---|
| Q1 | ¿Se aprueba `Customer.type = ''` («Sin informar»)? | **Sí**, usado explícitamente en esta importación. No cambian los tipos existentes ni el default del alta manual (`individual`). Condición fiscal: el `''` que ya existe |
| Q2 | Antecedente documental de los CUIT compartidos | **Recuperado** y leído sin modificarlo, fuera del repositorio (§15.2). Los perfiles con CUIT compartido siguen retenidos, sin impedir ensayar el resto |
| Q3 | ¿Etiquetas `SH: …` o solo traza? | **Ninguna de las dos tal cual**: la ficha muestra «Datos por revisar» con motivos legibles; el detalle técnico y los valores originales quedan en la traza. **No se escriben etiquetas** (§15.1) |

---

## 15. IMP-2 — implementación y resultados ejecutados (2026-11-20)

### 15.1 Qué se implementó

**Modelo**

- `Customer.CustomerType.UNSPECIFIED = ''` («Sin informar») y `blank=True` (migración
  `customers/0015`, solo cambia la definición del campo).
  - El default sigue en `individual`, y ningún cliente existente cambia.
  - El formulario ofrece «Sin informar», pero el alta manual sigue precargando «Persona».
- `ExternalSourceRecord`: entidades `customer` y `customer_card`, y la FK `customer` (`PROTECT`).
  Migración `imports/0002`.

**Importación** (`imports/sh_customers.py`, comando `import_sh_customers`)

- Simula por defecto. `--apply` exige `--confirm-database <NAME>`.
- Opciones `--accept-new-file` y `--report`, como en IMP-1.
- Lectura en solo lectura con un **autorizador de SQLite**: solo se pueden leer `clientes_candidatos` y
  `vinculos_clientes_sh`. Leer `cuentas_por_conciliar` o cualquier otra tabla falla.
- Un cliente por perfil SH. Traza por perfil y por cada ficha. La huella de contenido incluye las
  fichas, así que una ficha agregada a un perfil ya importado cuenta como `changed`.
- Estados: `create`, `noop`, `held`, `changed`, `missing`, `conflict_document`, `conflict_email`,
  `conflict_phone`, `conflict_card` y `error`. `same_name` es solo un aviso.
  - Los conflictos se buscan entre **todos** los clientes del negocio, incluidos los ya importados,
    porque la restricción única de documento y el emparejamiento de Turnos también los alcanzan.
  - El teléfono solo entra en conflicto con clientes **activos**, igual que el emparejamiento de
    Turnos.
- El reporte y la salida separan tres grupos:
  - **Retenidos**: no bloquean y no se crean.
  - **Bloqueantes**: impiden aplicar.
  - **Avisos**: informativos.
- Altas en bloque, todo o nada. Bajo el lock del negocio se rehace el plan.

**Ajustes respecto de §14**

- **Sin etiquetas `SH:`** (decisión Q3). Los avisos se derivan de `raw['review']` en la traza, que
  guarda el código, el estado técnico del origen y el valor original.
- Un aviso sigue pendiente **mientras el dato del cliente esté vacío**:
  - editar otra cosa, por ejemplo el nombre, no lo resuelve;
  - cargar ese dato sí lo resuelve.
  
  No hay estado extra en el cliente.

**«Datos por revisar»**

- `GET /customers/{id}/` agrega `data_review`: motivos legibles, **sin** valores originales. Lo ve
  cualquiera que vea la ficha.
- `GET /customers/{id}/data-review/` exige `manage_customers`, porque es quien puede corregir el dato.
  Devuelve el valor original, el estado del origen, el perfil SH y el lote.
- Los teléfonos retenidos no se descartan. Tampoco se escriben en `phone`, así que **no** sirven
  para WhatsApp, envíos ni emparejamiento de Turnos.
- En la web:
  - la sección «Datos por revisar» va en la ficha;
  - el botón «Ver datos originales» aparece solo con `manage_customers`;
  - el selector de tipo tiene «Sin informar».
- No se crea ninguna preferencia ni consentimiento de contacto.

### 15.2 Antecedente documental (leído sin modificarlo)

Se leyó desde una copia extraída fuera del repositorio. Los documentos que se importan coinciden con
la propuesta vigente del antecedente; los identificadores que quedaron sin resolver están entre los
documentos pendientes, que se importan vacíos con su aviso. El antecedente **no da ninguna regla**
para los perfiles con CUIT compartido, así que siguen retenidos (P5).

### 15.3 Pruebas (datos ficticios)

- **`imports.tests.test_sh_customers_import`: 21 OK.** Cubren:
  - simulación sin escrituras;
  - mapeo sin inventar valores (tipo y condición fiscal sin informar, cero inicial, dirección sin
    espacio sobrante, sin etiquetas, notas ni consentimientos);
  - nombres repetidos separados y la unificación con dos fichas;
  - retenidos, que no bloquean;
  - conflictos de documento, email y teléfono, sin escrituras ni vínculos;
  - un cliente inactivo con el mismo teléfono no bloquea;
  - `same_name` como aviso;
  - errores y duplicados dentro del archivo, archivo equivocado y ficha huérfana;
  - `changed`, ficha nueva, `missing` y archivo nuevo con aceptación explícita;
  - una falla a mitad de la carga revierte todo y deja el lote `failed`;
  - el vínculo de Turnos con un teléfono escrito, y que un teléfono retenido no vincula;
  - que las cuentas nunca se leen;
  - en la API: los motivos sin originales, 403 sin `manage_customers`, los originales con permiso,
    editar solo el nombre conserva `''`/`''` y el aviso, cargar el teléfono resuelve solo ese aviso, y
    el alta manual sigue en `individual`.
- `imports` completo: 36 OK.
- Clientes y Turnos:
  - `appointments.test_customer_core_access`, `test_customer_picker`, `test_customer_history`,
    `customers.test_notes` y `test_contact_preferences`: **120 OK**;
  - `customers.tests`: solo fallan las 7 `CustomerHistoryAPITests` conocidas (403 por plan
    `starter`, fallas previas).
- **Web:**
  - vitest `clientes/` y `features/customers/`: 167 OK, incluidas 5 nuevas
    (`customer-data-review-imp2.test.tsx`);
  - `npm run type-check` OK;
  - ESLint sin errores en los archivos tocados.
  - Un error no manejado de `customer-quick-actions.test.tsx` (un mock sin `refetch`) también
    aparece **sin** estos cambios.

### 15.4 Ensayo en la base descartable

Se ensayó en una base descartable, con una copia de la preparación de datos fuera del repositorio:
simulación, aplicación, repetición (`no_changes`) y repetición después de editar un nombre en
pantalla (la edición se conserva). Se verificaron contra el archivo los conteos de clientes y fichas,
las unificaciones, los nombres repetidos, documentos, teléfonos y emails; que no se crean etiquetas,
notas ni preferencias; que los retenidos no tienen cliente ni traza; el vínculo de Turnos, y que
stock, ventas y caja no cambian. También se recorrió la pantalla con un dueño y un `viewer` de
ensayo.

Los resultados con cifras del comercio quedan en la versión local del contrato, que no se publica.

### 15.5 Fuera de IMP-2 y requisitos de la carga real

- **No incluido:**
  - cuentas y saldos (P10);
  - cuenta corriente y ARCA;
  - consentimientos;
  - los perfiles con CUIT compartido (P5);
  - P14 y P16, que no se ampliaron.
- **Requisitos antes de la carga operativa:**
  - P13 (importador `.xlsx`);
  - correr IMP-1 e IMP-2 en el negocio real, con `--confirm-database` y en un lote revisado, en un
    paso aparte.

---

## 17. IMP-3 — alcance definido (implementado: ver §18)

**Objetivo.** Cargar existencias **aprobadas** por ubicación, con trazabilidad y sin el importador
`.xlsx`. Usa el mismo patrón que IMP-1/IMP-2: un comando nuevo, simulación por defecto,
`--apply --confirm-database`, lote `ImportBatch` con `stage='stock'` y huella del contenido.

### 17.1 Entrada: existencias aprobadas por ubicación

- **Un archivo por ubicación y por corte.** Cada archivo declara en su cabecera, y el comando lo
  exige explícitamente (nunca se infiere):
  - la ubicación destino, por nombre exacto de una `StockLocation` activa del negocio;
  - la fecha y hora de corte, con zona horaria;
  - quién aprobó el conteo y cuándo.
- **Formato propuesto:** CSV UTF-8 o SQLite de preparación, con las columnas `id_sh` (o
  `codigo_sh`), `cantidad_texto`, `unidad`, `estado_conteo` y `observacion`.
  - Las cantidades vienen como **texto**: nunca un número de planilla que pierda ceros o decimales.
- **Los respaldos históricos** (`stock_historico_local`, `stock_historico_deposito`) **no son stock
  inicial por defecto**. Solo entran si el comercio los aprueba explícitamente como corte de una
  ubicación, con su fecha. Sin esa aprobación, el comando los rechaza aunque tengan el formato.
- **Nunca se suman ubicaciones.** Local y Depósito van en lotes separados, cada uno con su corte.

### 17.2 Identificación del producto

- Solo por **correspondencia aprobada**: la traza `ExternalSourceRecord` de IMP-1 (`entity='product'`,
  `source_id`/`source_code` → `product`).
- **Nunca por nombre** ni por un SKU sin traza.
- Una fila sin correspondencia se clasifica como `unmatched` y bloquea. Para el Depósito, cuyo cruce
  por SKU es documental (`resultado_cruce_sku`), solo entran las filas cuyo producto tenga traza; el
  resto queda informado.
- Los artículos de referencia sin SKU en el catálogo no generan productos (§3.4).

### 17.3 Unidades y decimales

- **La unidad de cada fila es explícita** y debe coincidir con la unidad aprobada del producto. Sin
  unidad, o con una unidad distinta, la fila da error. No se convierte nada.
- Colorantes y filtros quedan **bloqueados** hasta que P7 apruebe su unidad y conversión.
- `Decimal(texto)` exacto, ≥ 0. El destino guarda **2 decimales**: una cantidad con más decimales es
  **error de fila**, nunca se redondea en silencio.
- Las cantidades fraccionarias válidas (por ejemplo, 41,5 m) se aceptan tal cual.

### 17.4 Stock cero confirmado frente a producto sin contar

| Estado de la fila | Significado | Efecto |
|---|---|---|
| `counted` con cantidad > 0 | Conteo aprobado | Movimiento de apertura por esa cantidad en la ubicación |
| `counted` con cantidad 0 | **Cero confirmado** | Saldo creado en 0, con traza del conteo. Queda registrado como contado |
| `not_counted`, o el producto no está en el archivo | **Sin contar** | No se crea saldo ni movimiento. Se informa aparte. Nunca se convierte en 0 |

La pantalla de stock debe poder distinguir «0 contado» de «sin dato» (por la traza del lote). Eso se
define en la implementación.

### 17.5 Simulación, conflictos, atomicidad y repetición

- **Simulación por defecto.** El reporte separa filas a cargar, ceros confirmados, sin contar,
  bloqueantes y avisos.
- **Bloqueantes:**
  - `unmatched`;
  - unidad o decimales inválidos;
  - ubicación inexistente o inactiva;
  - **saldo destino distinto de 0 o con reservas** antes de cargar (la apertura no pisa un saldo
    existente);
  - producto repetido en el archivo;
  - fila ya cargada con otro contenido (`changed`);
  - ficha cargada que falta en un archivo nuevo (`missing`).
- **Atomicidad:** todo o nada, bajo el lock del negocio, con los saldos bloqueados en el orden global
  (`stock_lock_key`).
- **Repetición:** la traza por (ubicación, corte, producto) da `noop`. Nunca hay un segundo
  movimiento. Un archivo distinto exige `--accept-new-file`, y aun así `changed` y `missing`
  bloquean.
- **Movimiento:** `IN` de apertura con nota, lote y fecha de corte. No se usa `ADJUST` absoluto
  (§3.4).

### 17.6 Operaciones posteriores al corte

- Las ventas, compras, traslados y ajustes ocurridos en Mi Rubro **después** del corte no se
  descartan ni se recalculan en silencio.
- Si la ubicación ya tiene movimientos de esos productos con fecha posterior al corte, la fila
  **bloquea** (el saldo destino no está en 0) y el reporte lista esos movimientos.
- La regla de conciliación (cargar el corte y reaplicar lo posterior, o recontar) es una decisión del
  comercio antes de aplicar. **No se automatiza en IMP-3.**
- La operación en SH entre el corte y la puesta en marcha no se importa. Si hace falta, se resuelve
  con un nuevo corte más cercano.

### 17.7 Ensayo y requisitos

- **El ensayo usará cantidades ficticias** sobre la base descartable hasta contar con existencias
  aprobadas. Ninguna cantidad de los respaldos históricos se usa como dato de ensayo presentado como
  real.
- ~~**Requisitos para implementarlo:** P6 y P7.~~ **Corregido (§18.1):** P6 (corte aprobado del
  Local y certificación del corte del Depósito) y P7 (unidades de colorantes y filtros) bloquean la
  **carga real**, no el desarrollo ni el ensayo con datos ficticios.
- **Requisitos para la carga real:** P13 contenido (§16) e IMP-1 aplicado en el negocio real.

---

## 18. IMP-3 — implementación y ensayo con datos ficticios (2026-11-21)

### 18.1 Corrección de requisitos: P6 y P7

§17.7 decía que P6 y P7 eran requisito para **implementar** IMP-3. Eso no es así.

- P6 (corte aprobado) y P7 (unidades de colorantes y filtros) bloquean la **carga real** de esos
  datos.
- **No bloquean** desarrollar ni probar el mecanismo, que se hizo con archivos y cantidades
  ficticias.
- Mientras P7 no esté resuelto, los colorantes y filtros no tienen correspondencia aprobada con
  unidad. Sus filas quedan **retenidas** (§18.4), nunca se cargan por defecto.

### 18.2 Qué se implementó

| Pieza | Dónde |
|---|---|
| Lote con ubicación, corte y aprobación declarada | `ImportBatch.location`, `cutoff_at`, `cutoff_text` (texto exacto del archivo) y `declared_approval`. Migración `imports/0003_stock_opening` |
| Correspondencia aprobada | `StockCorrespondence`: (ubicación, artículo de origen) → producto, por la ficha IMP-1 (`catalog_record`), con la **unidad aprobada**. Única por (ubicación, artículo) y por (ubicación, producto). Inmutable |
| Apertura | `StockOpening`: una sola por (ubicación, producto). `quantity` 0 = cero contado, sin movimiento. Con cantidad, `movement` apunta al `IN` de apertura |
| Servicio | `imports/sh_stock.py`: lectura, plan, simulación y aplicación de las dos etapas |
| Comando | `import_sh_stock correspondencia\|apertura --business … --file …`, con `--apply --confirm-database <base>` y `--report` |
| Inventario | Se reutilizan `lock_active_locations`, `lock_stock_records` (`stock_lock_key`) y `register_stock_movement`. No se cambió código de inventario |

**Diferencias con §17** (manda esta sección):

- **Dos etapas en vez de una.** `Product` no tiene unidad, y la equivalencia entre un artículo del
  Depósito y un producto tiene que estar aprobada antes. Por eso la correspondencia es un archivo
  propio, aprobado, previo a cualquier apertura.
- **Retener en vez de bloquear.** Las filas sin correspondencia o con una unidad que no coincide con
  la aprobada quedan **retenidas**: no se cargan, no bloquean al resto y quedan sin dato. Los errores
  de formato o de cantidad sí bloquean el archivo entero.
- **Una apertura por producto y ubicación, para siempre.** La clave no es (ubicación, corte, producto):
  un segundo corte para el mismo producto es un conflicto, no una apertura nueva.
- Los lotes usan `stage='stock_correspondence'` y `stage='stock_opening'`, con
  `source_db='local'|'deposito'`.

### 18.3 Formato definitivo

Los dos archivos son CSV UTF-8 (se acepta BOM).

- Arriba van las líneas de cabecera `# clave: valor`.
- Después, la fila de columnas, **exactamente** en este orden.
- Todo se lee como texto, sin conversiones.
- Una coma dentro de un valor exige comillas. Si no, la fila tiene una columna de más y se rechaza
  el archivo entero; pasó en el ensayo, §18.8.

**Cabecera común**

| Clave | Regla |
|---|---|
| `formato` | `mirubro-correspondencia-stock-v1` o `mirubro-apertura-stock-v1` |
| `sistema` | `sh` |
| `origen` | `local` o `deposito`: la base SH de esa ubicación. Debe coincidir con el de la correspondencia aprobada |
| `ubicacion_id` | **Identificador** (UUID) de una `StockLocation` **activa** del negocio. Una ubicación de otro negocio no existe acá. Corregido en §18.11: antes era el nombre exacto |
| `ubicacion` | Opcional e informativo. Si difiere del nombre actual, se informa (`location_name_differs`) y se usa el identificador |
| `aprobado_por`, `aprobado_el` | Obligatorios. `aprobado_el` es ISO 8601 con zona horaria. Se guardan como **aprobación declarada** (`verified_by_system: false`): el sistema no verifica quién aprobó |
| `corte` | Solo en la apertura. ISO 8601 **con** zona horaria explícita (`-03:00`), no posterior al momento de carga. Se guarda el instante en UTC y el texto original |
| `nota` | Opcional |

**Correspondencia: columnas `id_sh,codigo_sh,id_catalogo,unidad`**

- `id_catalogo` es el `id_sh` de la ficha IMP-1 (catálogo del Local).
- En el **Local**, `id_sh` y `codigo_sh` deben ser los de esa misma ficha.
- En el **Depósito**, la fila es la equivalencia aprobada. El mismo SKU, sin esta fila, no vincula
  nada.
- Las unidades aprobables son, como vocabulario cerrado:
  - `unidad`;
  - `litro` y `mililitro`;
  - `kilogramo` y `gramo`;
  - `metro` y `metro_cuadrado`.
- «litros» o «unidades» **no** son códigos.
- La unidad de un producto debe ser la misma en todas las ubicaciones.

```text
# formato: mirubro-correspondencia-stock-v1
# sistema: sh
# origen: deposito
# ubicacion_id: 0b5e0c1e-0000-4000-8000-00000000de90
# ubicacion: Depósito
# aprobado_por: Encargado ficticio (ensayo)
# aprobado_el: 2026-11-21T09:00:00-03:00
id_sh,codigo_sh,id_catalogo,unidad
7001,0093/LAT-20,93001,unidad
```

**Apertura: columnas `id_sh,codigo_sh,cantidad,unidad,estado_conteo,observacion`**

- `estado_conteo` es `contado` o `sin_contar`.
- `cantidad`:
  - en una fila contada es obligatoria: dígitos y punto decimal, sin signo, coma, exponente ni
    separador de miles;
  - debe ser ≥ 0, tener **hasta 2 decimales exactos** (`1.230` vale 1,23; `1.234` es error) y no
    superar 9.999.999.999,99;
  - en una fila `sin_contar` va vacía.
- `unidad` es obligatoria en una fila contada.

```text
# formato: mirubro-apertura-stock-v1
# sistema: sh
# origen: local
# ubicacion_id: 0b5e0c1e-0000-4000-8000-0000000010ca
# ubicacion: Local
# corte: 2026-11-20T20:00:00-03:00
# aprobado_por: Encargado ficticio (ensayo)
# aprobado_el: 2026-11-21T09:00:00-03:00
# nota: Cantidades ficticias
id_sh,codigo_sh,cantidad,unidad,estado_conteo,observacion
93001,0093/LAT-20,3,unidad,contado,
93002,0093/ROD-1,0,unidad,contado,cero confirmado
93003,0093/CINTA,41.5,metro,contado,rollo abierto
93004,0093/COL-1,250,mililitro,contado,unidad sin aprobar
93005,0093/LIJA,,,sin_contar,
```

### 18.4 Clasificación de filas

**Correspondencia**

- **Se crea:** `create`.
- **Sin cambios:** `noop`.
- **Bloquean:**
  - `error`: formato, unidad fuera del vocabulario, ids repetidos, o dos artículos para un producto;
  - `unmatched_catalog`: no existe la ficha IMP-1;
  - `changed`: ya aprobada con otro contenido;
  - `conflict_product`: el producto ya corresponde a otro artículo en la ubicación;
  - `conflict_unit`: otra unidad aprobada en otra ubicación.

**Apertura**

| Estado | Tipo | Efecto |
|---|---|---|
| `open` | Se carga | `IN` de apertura en la ubicación + `StockOpening` |
| `open_zero` | Se carga | **Cero contado**: saldo en 0 y `StockOpening` con cantidad 0, **sin** movimiento `IN` de 0 |
| `noop` | Sin cambios | Ya abierta con el mismo corte, cantidad y unidad (aunque cambie el archivo o el lote) |
| `not_counted` | Informativa | **Sin contar**: ni saldo, ni movimiento, ni apertura |
| `absent` | Informativa | Con correspondencia pero **ausente del archivo**: sin dato. No equivale a 0 |
| `absent_opened` | Informativa | Ya abierta antes; no figura en este archivo |
| `unmatched` | **Retenida** | Sin correspondencia aprobada en esa ubicación |
| `unit_unknown` | **Retenida** | Unidad fuera del vocabulario («unidades», «litros») |
| `unit_mismatch` | **Retenida** | Unidad válida pero distinta de la aprobada. No se convierte |
| `error` | **Bloquea** | Formato, cantidad, precisión, rango, estado de conteo o fila repetida |
| `conflict_code` | **Bloquea** | El código no coincide con el de la correspondencia |
| `conflict_opening` | **Bloquea** | Ya abierta con otra cantidad, unidad o corte. No se reemplaza |
| `stock_not_empty` | **Bloquea** | Saldo físico o reservado distinto de 0: no se sobrescribe un inventario que opera |
| `prior_movements` | **Bloquea** | Saldo en 0 pero con movimientos en la ubicación. Se listan y se marca cuáles son posteriores al corte |

Con cualquier fila bloqueante no se escribe nada (lote `rejected`).

Si el lote escribió pero la ubicación no quedó con todo su inventario abierto, el estado es
`applied_partial`, no `applied` (§18.11). Eso pasa cuando hay filas retenidas o sin contar, o
productos con correspondencia sin apertura.

Los errores de cabecera también rechazan el lote entero:

- formato;
- zona horaria del corte;
- corte futuro;
- aprobación faltante;
- origen distinto del de la correspondencia;
- ubicación inexistente, ajena o inactiva.

### 18.5 Transacción y concurrencia

La simulación no escribe nada (solo el lote `simulated`). Al aplicar, todo ocurre en una transacción:

1. **Negocio con `FOR NO KEY UPDATE`.** Serializa las ejecuciones de IMP-3 de ese negocio.
2. **Ubicación con `FOR SHARE`** (`lock_active_locations`). Espera a una desactivación en curso y la
   impide mientras dure la carga.
3. **Saldos en el orden global** (`lock_stock_records`, `stock_lock_key`). Crea en 0 los saldos que
   falten.
4. **Revalidación completa** con los saldos ya bloqueados: saldo, reservas, movimientos y aperturas.
   Lo que otro escritor confirmó entre la simulación y este punto aparece acá y bloquea.
5. **Escritura:** `register_stock_movement(IN)` y `StockOpening`. Un error en cualquier punto
   revierte todo, incluidos los saldos creados en el paso 3.

**Hallazgo de la prueba de carrera.** La primera versión bloqueaba el negocio con `FOR UPDATE`, como
IMP-1 e IMP-2.

- Todo movimiento nuevo referencia al negocio por FK, y PostgreSQL toma `FOR KEY SHARE` sobre esa
  fila.
- Un escritor que ya tenía bloqueado el saldo esperaba al importador, mientras el importador esperaba
  ese saldo: **deadlock** (40P01), reproducido en la prueba.
- `FOR NO KEY UPDATE` no choca con `KEY SHARE` y sigue serializando las importaciones entre sí.
- IMP-1 e IMP-2 conservan `FOR UPDATE`, porque no bloquean saldos.

**Sin retrofechar.** El `IN` de apertura lleva la fecha real de la carga (`created_at`). El corte
queda en:

- `StockOpening.cutoff_at`;
- `metadata.cutoff_at` del movimiento;
- el lote (`cutoff_at` y `cutoff_text`).

El motivo del movimiento es `reason='stock_opening'`.

### 18.6 Operaciones posteriores al corte: qué detecta el sistema y qué no

**Evidencia que el sistema detecta y que bloquea la fila:**

- **Saldo** físico o reservado distinto de 0 en esa ubicación.
- **Movimientos** del producto en esa ubicación, de cualquier tipo:
  - ventas, incluidas las ventas offline ya sincronizadas;
  - entregas de pedidos y compras;
  - anulaciones de compra;
  - traslados y ajustes;
  - movimientos manuales y el importador `.xlsx` anterior.
- En la principal también cuentan los movimientos anteriores a PR3 sin ubicación (`location` NULL).
- El reporte lista cada movimiento con tipo, cantidad, fecha y si es **anterior o posterior al
  corte**.
- **Reservas** de pedidos confirmados, porque se reflejan en `reserved_quantity`.

**Lo que el sistema no puede ver, y queda para la conciliación del comercio:**

- Ventas, compras o movimientos registrados **en SH** entre el corte y la puesta en marcha.
- Movimientos físicos no registrados en ningún sistema: traslados a mano, roturas, préstamos.
- Ventas offline del POS **todavía no sincronizadas**. Cuando se sincronicen, descuentan sobre la
  apertura, que queda como base.
- Pedidos en borrador, que no reservan.

**La conciliación no se automatiza.** Ante `stock_not_empty` o `prior_movements` hay tres caminos, y
el comercio decide antes de aplicar:

- un corte nuevo más cercano;
- un recuento;
- un ajuste documentado aparte.

La apertura nunca compensa ni recalcula.

### 18.7 Pruebas automatizadas (Docker, PostgreSQL de compose, datos ficticios)

**`apps.imports.tests.test_sh_stock_opening`: 14 OK.** Las dos pruebas de carrera se repitieron 3
veces: OK.

| Prueba | Verifica |
|---|---|
| Circuito | Local 3 y Depósito 10 → total 13 |
| | Repetición con otro nombre y otro lote → `no_changes`, 13 y sin movimientos nuevos |
| | Traslado de 2 del Depósito al Local → 5 y 8 |
| | Venta de 1 (serializer compartido del POS, producto habilitado con precio aprobado) → 4 y 8 |
| | Repetir la apertura con el inventario operando → `no_changes`, 8 |
| | Productos sin cambios: activación, precio, costo y pendientes |
| | Corte en UTC, aprobación declarada no verificada, movimiento no retrofechado |
| Estados de fila | Cero contado (apertura sin movimiento, saldo 0) |
| | Sin contar y ausente: sin saldo |
| | Fracción 41,5 exacta |
| | Retenidas: «litros», `kilogramo` contra `unidad` aprobada, artículo sin correspondencia |
| Cantidades inválidas | `1.234`, `-1`, `"1,5"`, `1e3`, `" 3"`, vacía, `10000000000`, `tres` → archivo rechazado; tampoco entra la fila válida |
| Ubicación | De otro negocio, o inactiva → rechazo sin escrituras |
| SKU solo | Sin correspondencia del Depósito, el mismo SKU no carga nada |
| Segunda apertura | Otra cantidad u otro corte → `conflict_opening`. El mismo instante en otra zona horaria → `noop` |
| Inventario que opera | Saldo con movimiento, solo reserva, o saldo 0 con historia → bloquea; los movimientos se marcan posteriores al corte |
| Error intermedio | Falla simulada en el 2.º `IN` → sin saldos, movimientos ni aperturas; lote `failed`; el reintento aplica todo |
| Simulación y cabecera | La simulación no escribe |
| | Corte sin zona, corte futuro, sin aprobación, origen equivocado, otro formato → rechazo |
| Comando | Simula por defecto; `--apply` con otra base → error sin escrituras; con la base correcta, aplica |
| Correspondencia | Local con otro id, unidad cambiada (`changed`), ficha inexistente, unidad no aprobable, unidad distinta entre ubicaciones, dos artículos para un producto, producto ya tomado |
| Carrera 1 | La apertura tiene el saldo bloqueado y un `IN` concurrente espera (verificado con `pg_blocking_pids`): queda 3 + 5 = 8, dos movimientos, nada sobrescrito |
| Carrera 2 | Un escritor tiene el saldo y la apertura espera. La simulación previa decía «se puede abrir». La revalidación en la transacción ve el movimiento confirmado → `stock_not_empty`, saldo 5, sin apertura |

**Suites relacionadas en una sola corrida: 68 OK.**

- `apps.imports`: IMP-1, IMP-2 e IMP-3.
- `inventory.tests.test_legacy_import_guard`.
- `inventory.tests.test_stock_writer_lock_order`.

### 18.8 Ensayo en la base descartable

**Entorno**

- Base `mirubro_imp1_ensayo_descartable`.
- Negocio nuevo «ENSAYO IMP-3 Pinturería ficticia» con Local (principal), Depósito, «Depósito viejo»
  (inactivo) y un negocio ajeno con «Sucursal ajena».
- Catálogo IMP-1 cargado con el comando real desde una SQLite **ficticia** de 5 fichas.
- Se habilitó un producto con precio aprobado para vender.
- Ningún respaldo histórico ni cantidad real. Archivos y salidas en el scratchpad de la sesión,
  fuera del repositorio.

| # | Paso | Resultado |
|---|---|---|
| 1 | Correspondencia Local (simulación y aplicación) | 4 creadas. El colorante quedó **sin** correspondencia (P7) |
| 2 | Correspondencia Depósito | 1 creada (`7001 → 93001`) |
| 3 | Apertura Local: simulación, luego `--apply` sin `--confirm-database`, luego aplicación | Simulación: 2 `open`, 1 `open_zero`, 1 `not_counted`, 1 `unmatched` (colorante). Sin confirmación: error sin escrituras. Aplicación: igual que la simulación |
| 4 | Apertura Depósito | El primer intento se **rechazó entero**: la observación tenía una coma sin comillas (7 columnas). Corregido el archivo: 1 `open`; el `7002` (mismo SKU que ROD-1, sin correspondencia) quedó retenido |
| 5 | Saldos (GET `stock/by-location/`) | LAT-20: **Local 3, Depósito 10, total 13** |
| 6 | Repetición (archivo renombrado, lote nuevo) | `no_changes`, 3 `noop`, sin movimientos |
| 7 | Otra cantidad (4) | `rejected`, `conflict_opening` |
| 8 | Precisión `1.234` | `rejected`, `error` |
| 9 | Ubicación inactiva / de otro negocio | `rejected` |
| 10 | Unidad «unidades» | Retenida (`unit_unknown`), `no_changes` |
| 11 | Traslado de 2 por API (`POST /inventory/transfers/`) | 201 → **Local 5, Depósito 8** |
| 12 | Venta de 1 por API (`POST /sales/`) | 201 → **Local 4, Depósito 8**, total 12. El log informó que no se creó la transacción de tesorería porque el negocio ficticio no tiene cuenta activa. Es preexistente y no afecta al stock |
| 13 | Repetición del Depósito con el inventario operando | `no_changes`, Depósito sigue en 8 |

**Estado final**

- **Aperturas:**
  - Local: LAT-20 3, CINTA 41,5 y ROD-1 0 (cero contado, sin movimiento);
  - Depósito: LAT-20 10.
- **Saldos:** solo esos cuatro. LIJA (sin contar) y COL-1 (retenido) **no tienen saldo**.
- **Movimientos:** 3 `IN` de apertura, más el traslado (OUT+IN) y la venta (OUT).
- **Productos:** sin cambios fuera de la habilitación previa del circuito. Los otros 4 siguen
  inactivos y con precio y costo pendientes.

### 18.9 Límites conocidos

- **Aprobación declarada, no verificada.** El sistema registra lo que dice el archivo; no autentica a
  quien aprobó.
- **Sin flujo de corrección.**
  - Una correspondencia aprobada no se edita: `changed` bloquea, como P12.
  - Una apertura no se deshace con el comando. Revertirla sería un ajuste documentado aparte.
- **La pantalla todavía no distingue «0 contado» de «sin dato».** El dato existe (`StockOpening`),
  pero no se expone en la web (P18).
- **Vocabulario de unidades cerrado.** Agregar una unidad es un cambio de código.

### 18.10 Condiciones para la carga real

1. **P6.** Un archivo de apertura **aprobado por el comercio** para cada ubicación, con su corte y
   zona horaria:
   - Local con su corte aprobado;
   - Depósito con su corte **certificado**.

   Los respaldos `stock_historico_*` **no** sirven por defecto. Solo entran si el comercio los
   aprueba explícitamente como corte de esa ubicación, con fecha.
2. **P7.** La unidad de colorantes y filtros, aprobada y escrita en su correspondencia. Sin eso,
   quedan retenidos. Las cantidades con más de 2 decimales deben corregirse en el archivo aprobado,
   porque no se redondean.
3. **P8.** Equivalencias del Depósito (las pendientes y las de descripción distinta): solo
   entran por la correspondencia aprobada del Depósito.
4. **IMP-1 aplicado en el negocio real,** con Local (principal) y Depósito creados. Los archivos
   los identifican por `ubicacion_id` (§18.11), así que los nombres pueden cambiar.
5. **Saldos en 0 y sin movimientos** en las dos ubicaciones para los productos a abrir. Si no, la
   conciliación se decide antes (§18.6).
6. **P13 contenido** (§16), ya cumplido en esta rama.
7. **Publicación.** Push, merge y despliegue, que incluyen la migración `imports/0003_stock_opening`.
   Nada de eso se hizo.
8. **Orden de ejecución:**
   - simulación;
   - revisión del reporte (retenidas, ausentes, sin contar);
   - `--apply --confirm-database` en una ventana sin operación de stock en esas ubicaciones.

### 18.11 Comprobaciones posteriores (2026-11-21)

**1. Una unidad por producto en todas las ubicaciones: ya estaba, ahora con prueba explícita.**

- La correspondencia rechaza (`conflict_unit`) una unidad distinta de la ya aprobada para el mismo
  producto en otra ubicación.
- La comparación se rehace dentro de la transacción, bajo el lock del negocio. Así, dos archivos
  simultáneos no pueden aprobar unidades distintas.
- La apertura exige la unidad de su correspondencia.
- Esto importa porque los traslados (`confirm_stock_transfer`) mueven la misma cantidad del mismo
  producto sin convertir.
- Prueba nueva, `StockUnitAcrossLocationsTests`:
  - el Depósito aprueba primero `litro`;
  - el Local con `unidad` y una tercera ubicación con `kilogramo` se rechazan;
  - el Local con `litro` se acepta.

**2. Apertura parcial explícita.**

- Estado nuevo del lote: `applied_partial` («Aplicado parcial»). Lo usa un lote que escribió, pero
  dejó la ubicación sin todo su inventario abierto.
- Campo nuevo `ImportBatch.summary` (migración `imports/0004_importbatch_summary_partial`) con:
  - filas abiertas (y cuántas son cero contado);
  - filas ya abiertas;
  - filas retenidas;
  - filas sin contar;
  - filas bloqueantes;
  - productos ausentes del archivo;
  - productos con y sin apertura en la ubicación;
  - `complete`.
- La apertura es **completa** solo si se cumplen las tres condiciones:
  - no hay filas retenidas;
  - no hay filas bloqueantes;
  - todo producto con correspondencia en la ubicación tiene apertura.
- El comando imprime `Cobertura de la ubicación: COMPLETA|PARCIAL` con esas cifras. Ante
  `applied_partial` agrega «ATENCIÓN: apertura PARCIAL. No es el inventario completo de la
  ubicación».

**3. Ubicación por identificador estable.**

- **Por qué se exigía el nombre exacto.** Era la forma de declarar la ubicación en un archivo
  escrito a mano. La correspondencia y la apertura ya se guardaban por FK, así que un renombrado no
  habilitaba una segunda apertura. Pero el archivo con el nombre anterior dejaba de resolver, y una
  ubicación **nueva** con ese nombre se habría tomado por la original.
- **Ahora** el archivo lleva `ubicacion_id` (obligatorio). El nombre es opcional e informativo.
- **Prueba:**
  - se abre el Depósito y luego se renombra a «Depósito central»;
  - el mismo archivo da `no_changes`, con el aviso del nombre;
  - otra cantidad da `conflict_opening`;
  - una ubicación nueva llamada «Depósito» no hereda la correspondencia y su fila queda `unmatched`.

**Resultados**

- `apps.imports.tests.test_sh_stock_opening`: **17 OK** (3 nuevas).
- Ensayo en la base descartable:
  - se aplicó la migración 0004;
  - se renombró el Depósito a «Depósito central»;
  - el archivo sin `ubicacion_id` se rechazó;
  - con `ubicacion_id`, el resultado fue `no_changes`, con el aviso de nombre y la cobertura PARCIAL
    (1 de 1 producto con apertura, más 1 fila retenida);
  - el Local dio cobertura PARCIAL, con 3 de 4 productos con apertura, 1 retenida y 1 sin contar.

---

## 19. Precios y costos aprobados del catálogo SH (implementado, 2026-11-21)

### 19.1 Qué resuelve y qué reutiliza

IMP-1 crea los productos **inactivos** con precio y costo pendientes (§10.2). El `.xlsx` está
bloqueado para catálogos SH (§16), así que no había forma trazable de cargar una lista aprobada
(plan de puesta en marcha, T1).

**Se reutiliza**

- `ImportBatch` con `stage='price'`, `source_db='local'`, la aprobación declarada y `summary`.
- La traza `ExternalSourceRecord` de IMP-1 como **única** vía para identificar el producto.
- El lector y el analizador decimal de IMP-3 (`read_file` y `parse_quantity`).
- El lock del negocio (`FOR NO KEY UPDATE`).

**Lo nuevo**

- `ProductPriceApproval` (migración `imports/0005_product_price_approval`).
- `imports/sh_prices.py`.
- El comando `import_sh_prices plantilla|lista`.

### 19.2 Plantilla y formato definitivo

`import_sh_prices plantilla --business <negocio> --output plantilla.csv` genera, sin escribir en la
base, una fila por ficha del catálogo SH:

- `id_sh`: el **identificador estable** de la traza.
- `sku` (el texto exacto de SH, con sus ceros iniciales), `nombre` (el actual) y `estado_catalogo`:
  **informativos**.
- `precio` y `costo`: **vacíos** siempre. Nunca se rellenan con 0, con el precio actual ni con
  valores de SH.
- `observacion`: libre, no se lee.

**Cabecera** (`# clave: valor`; la plantilla la trae vacía y sin completarla no se puede simular)

| Clave | Regla |
|---|---|
| `formato` | `mirubro-precios-v1` |
| `sistema`, `origen` | `sh` y `local` (el catálogo del Local) |
| `moneda` | `ARS`. Mi Rubro guarda pesos y no convierte; otra moneda rechaza el archivo |
| `vigencia` | `AAAA-MM-DD`, no futura: no se carga una lista que todavía no rige |
| `referencia_aprobacion` | Obligatoria. Por ejemplo: nombre y fecha de la lista aprobada |
| `aprobado_por`, `aprobado_el` | Obligatorios; `aprobado_el` con zona horaria. Se guardan como **aprobación declarada** (`verified_by_system: false`) |
| `nota` | Opcional |

**Valores.** Mismo formato que las cantidades de IMP-3 (§18.3):

- dígitos y punto decimal, ≥ 0;
- **hasta 2 decimales exactos**: `2500.10` vale; `1.234` es error, no se redondea;
- sin signo, coma, exponente ni separador de miles;
- máximo 9.999.999.999,99.

**Ejemplo ficticio** (completado a partir de la plantilla)

```text
# formato: mirubro-precios-v1
# sistema: sh
# origen: local
# moneda: ARS
# vigencia: 2026-11-20
# referencia_aprobacion: Lista Público FICTICIA de ensayo
# aprobado_por: Encargado ficticio (ensayo)
# aprobado_el: 2026-11-20T18:00:00-03:00
# nota: Precios ficticios
id_sh,sku,nombre,estado_catalogo,precio,costo,observacion
94001,0094/LAT-04,LATEX FICTICIO PRECIOS 4 L,candidate_local_catalog_not_import_approved,2500,1300.25,
94002,00941,RODILLO FICTICIO PRECIOS,candidate_local_catalog_not_import_approved,1890.50,,
94004,0094/OLD-1,ESMALTE FICTICIO DISCONTINUADO,history_only_discontinued_confirmed,999,,
94005,0094/LIJA,LIJA FICTICIA PRECIOS,candidate_local_catalog_not_import_approved,0,,
```

### 19.3 Reglas, campo por campo (precio y costo por separado)

| Estado | Cuándo | Efecto |
|---|---|---|
| `pending` / `omitted` | Celda vacía | Nada. El dato sigue pendiente o conserva su valor: **un campo omitido no borra ni pone en 0** |
| `zero_held` | 0 explícito | Retenido: no se carga y el pendiente sigue (§19.4) |
| `set` | Primer valor > 0 de un campo pendiente | Se carga y se limpia el pendiente. El precio fija `price_confirmed_at`, igual que la API de producto |
| `noop` | El mismo valor que ya se aprobó por esta vía | Nada, **aunque el producto se haya editado después** en Mi Rubro: la edición se conserva |
| `changed` | Otro valor para un campo ya aprobado por esta vía | **Bloquea** |
| `conflict_manual` | Campo sin pendiente y sin aprobación por esta vía (se cargó a mano) | **Bloquea**: no se pisa |

**También bloquean, con todo el archivo:**

- formato o rango inválido;
- `id_sh` vacío o repetido;
- un `id_sh` que no es una ficha del catálogo SH de **este** negocio. Nunca se resuelve por SKU ni
  por nombre.

**SKU distinto del de la traza** (por ejemplo, una planilla que perdió el cero inicial): solo se
informa. Se usa el `id_sh` y el SKU no cambia.

**Una aprobación por campo.** La base garantiza que cada campo se aprueba por esta vía **una sola
vez**: hay una restricción única para el precio y otra para el costo. Repetir el mismo lote, con
otro nombre de archivo o en otro lote, no vuelve a aplicar.

### 19.4 El 0 explícito

- **Regla vigente, sin cambios** (§10.2, `catalog/serializers.py`): solo un valor **mayor que 0**
  resuelve un precio o costo pendiente. El 0 guardado es el default del campo, no un dato.
- **En la lista**, un 0 escrito no es una celda vacía. Se informa aparte (`zero_held`, «0
  retenidos»), no se carga y el pendiente sigue, igual que en la API.
- **No cambia la política global de precios 0.** Un producto creado a mano puede seguir teniendo
  precio 0. Los renglones en 0 siguen la regla de §13.
- **Si el comercio necesita productos a precio 0** (por ejemplo, de regalo), es una decisión aparte.
  No se resuelve con esta carga.

### 19.5 Simulación, aplicación y traza

1. `import_sh_prices lista --file lista.csv` **simula**. Deja un lote `simulated` con el reporte y
   la huella del plan (`summary.plan_sha256`).
2. Para aplicar hay que pasar `--apply --confirm-database <base> --usuario <email> --simulacion
   <lote>`.
   - `--usuario` debe ser un miembro del negocio con `manage_products`. Queda como `created_by` del
     lote: es **quién ejecutó**.
   - El lote de simulación tiene que ser del mismo contenido.
3. **Dentro de la transacción** la aplicación sigue estos pasos:
   - bloquea el negocio;
   - bloquea los productos de la lista con `FOR NO KEY UPDATE` (no choca con las ventas, que solo
     los referencian);
   - rehace el plan;
   - **rechaza si la huella difiere de la simulada**.

   La huella cubre precio, costo, pendientes, activo, SKU, nombre, barras, categoría y
   `updated_at` de cada producto. Cualquier cambio desde la simulación obliga a simular de nuevo.
4. **Todo o nada.** Con cualquier fila bloqueante no se escribe nada. Un error a mitad de la carga
   revierte todo y deja el lote `failed`.
5. **Escritura acotada:** `update()` solo de `price`, `price_pending`, `price_confirmed_at`, `cost`,
   `cost_pending` y `updated_at`.
6. **Traza por producto** (`ProductPriceApproval`):
   - lote (archivo, huella, quién ejecutó, aprobación declarada);
   - moneda, vigencia y referencia;
   - valores aprobados;
   - **valores y banderas anteriores**;
   - fila original.

### 19.6 Precio aprobado no es producto habilitado

- La carga **nunca activa**: `is_active` no se escribe.
- Los discontinuados (`history_only_discontinued_confirmed`) pueden recibir precio, que queda como
  dato, y **siguen inactivos**. El reporte los cuenta aparte.
- **No toca:**
  - SKU, nombre, barras ni categoría;
  - clientes;
  - stock, movimientos ni reservas.

### 19.7 Pruebas (Docker, PostgreSQL de compose, datos ficticios)

**`apps.imports.tests.test_sh_prices`: 12 OK.** La de carrera se repitió 2 veces más: OK.

El catálogo de prueba se arma con el comando real de IMP-1 sobre una SQLite ficticia.

| Prueba | Verifica |
|---|---|
| Plantilla | `id_sh`, SKU con cero inicial, nombre y estado; precio y costo vacíos en todas las filas; la plantilla sin completar se rechaza; no escribe |
| Pendiente → aprobado | Precio y costo cargados, `price_confirmed_at` fijado, costo omitido sigue pendiente, discontinuado con precio e inactivo |
| | Identidad intacta (SKU, nombre, barras, categoría, activo); sin saldos ni movimientos |
| | Traza con los valores anteriores y quién ejecutó; activar después queda permitido por la regla vigente |
| Repetición | Mismo archivo y archivo renombrado → `no_changes`; una edición posterior por la API de producto (3100) se conserva |
| Bloqueantes | Otro precio para uno ya aprobado (`changed`) y un precio cargado a mano (`conflict_manual`) → rechazo sin escrituras, incluida la fila válida |
| 0 explícito | Precio y costo 0 → `zero_held`, distinto de la celda vacía; el pendiente sigue y no hay `price_confirmed_at` |
| Filas inválidas | `1.234`, `-5`, `"1,5"`, `1e3`, `10000000000`, id inexistente, id vacío, id repetido → archivo rechazado |
| SKU | Uno sin el cero inicial solo se informa. Otro negocio con el mismo SKU no se toca |
| Cabecera | Rechazos: otra moneda, vigencia futura o mal escrita, sin referencia, aprobación sin zona horaria, otro origen |
| Simulación obligatoria | Sin simulación, o con la de otro contenido → rechazo. Un cambio del producto después de simular → «cambió desde la simulación» |
| Error intermedio | Falla en la 2.ª fila → nada escrito, lote `failed`; el reintento aplica todo |
| Comando | Plantilla; simulación por defecto; `--apply` exige base, simulación y usuario; un `viewer` se rechaza |
| Carrera | Una edición manual tiene el producto bloqueado y la carga espera (verificado con `pg_blocking_pids`). Al confirmarse la edición, la revalidación ve `conflict_manual` y rechaza: el 900 manual se conserva y no hay traza |

**Corrida conjunta: 92 OK.** Incluye `apps.imports` completo (IMP-1, IMP-2, IMP-3 y precios) y
`catalog.tests.test_product_sellability`.

### 19.8 Ensayo en la base descartable (datos ficticios)

**Entorno**

- Base `mirubro_imp1_ensayo_descartable`.
- Negocio nuevo «ENSAYO PRECIOS Pinturería ficticia».
- Catálogo de 5 fichas ficticias cargado con el comando real de IMP-1, entre ellas un SKU
  `00941`, con cero inicial, y un discontinuado.
- Precios inventados para el ensayo. Archivos y salidas en el scratchpad de la sesión, fuera del
  repositorio.

| # | Paso | Resultado |
|---|---|---|
| 1 | Plantilla | 5 fichas, precio y costo vacíos, cabecera vacía |
| 2 | Simulación | Precio: 4 a cargar, 1 retenido (0 explícito). Costo: 1 a cargar, 4 siguen pendientes. 1 discontinuado con precio |
| 3 | `--apply` sin `--simulacion` | Error, sin escrituras |
| 4 | Aplicación (`--usuario` dueño) | `applied`. Los 5 siguen **inactivos**. LIJA (0) sigue pendiente. Costos omitidos siguen pendientes. `00941` intacto. **0 saldos y 0 movimientos**. Traza con valores anteriores (0, pendiente) y el email de quien ejecutó |
| 5 | Repetición con el archivo renombrado | `no_changes` |
| 6 | Edición posterior por API (`PATCH` precio 2750) y repetición | `no_changes`; queda 2750 |
| 7 | Lista con otro precio para el látex | Simulación con 1 bloqueante (`changed`) y el aviso de que no se puede aplicar |

La carrera y la reversión ante error se cubrieron en las pruebas automatizadas (§19.7), no en este
ensayo.

### 19.9 Cómo se prepara y revisa el archivo real

1. **Después de IMP-1 en el negocio real**, generar la plantilla **de ese negocio**. Los `id_sh` son
   los de su traza.
2. **El comercio completa** `precio` (lista Público = `Product.price`, decisión del comercio) y, si los tiene,
   `costo`.
   - Abrir el CSV como **texto**, en UTF-8: en la importación de la planilla, todas las columnas
     tipo Texto. No convertirlo a `.xlsx` (§1.4).
   - No tocar `id_sh`. El SKU puede perder el cero inicial sin consecuencias (§19.3), pero es mejor
     conservarlo.
   - Punto decimal, sin separador de miles.
   - **Vacío** = todavía no aprobado. **0** no aprueba (§19.4).
   - **No copiar precios históricos de SH** ni de listas viejas. Solo la lista vigente aprobada.
3. **Completar la cabecera:**
   - vigencia;
   - referencia de la lista;
   - quién aprobó y cuándo, con zona horaria.
4. **Decisión pendiente:** si el precio de la lista incluye IVA. Mi Rubro guarda un solo precio de
   venta.
5. **Simular** y revisar el reporte (`--report`):
   - pendientes que quedan;
   - 0 retenidos;
   - discontinuados con precio;
   - SKU que difieren;
   - bloqueantes (se corrigen en el archivo y se vuelve a simular).
6. **Aplicar** la misma versión, con `--simulacion`, `--usuario` y `--confirm-database`, en una
   ventana sin edición de productos. Si alguien edita un producto en el medio, la aplicación se
   rechaza y hay que volver a simular.
7. **Guardar** el reporte y el archivo aprobado como evidencia, fuera del repositorio.

### 19.10 Cómo se habilitarán después los productos

- **Hoy:** en **Productos**, un producto con precio aprobado se puede activar uno por uno. La regla
  vigente lo permite y la base impide activar con el precio pendiente.
- **Qué se habilita lo decide el comercio:**
  - nunca los discontinuados;
  - los colorantes y filtros, después de P7, si se venden por unidad.
- **No hay activación masiva.** Si el comercio la necesita para cientos de productos, es un bloque
  aparte, con su lista aprobada de habilitación y su traza. No se mezcla con la aprobación de
  precio.
- **Criterio:**
  - ningún producto activo con precio pendiente (lo garantiza la base);
  - ningún discontinuado activo;
  - la lista de habilitados coincide con la aprobada.

### 19.11 Límites

- **Primera carga, no actualización.** Cada campo se aprueba por esta vía una vez. Los cambios de
  precio posteriores se hacen hoy en Productos. Una actualización masiva de listas sería otro
  bloque, con su propia regla de vigencia.
- **La vigencia es la declarada.** No hay historial de precios ni precios programados.
- **Solo ARS.** No hay listas múltiples; la única lista es Público (`Product.price`).
- **Aprobación declarada, no verificada.** Lo que sí se verifica es el usuario que ejecuta y su
  permiso.
