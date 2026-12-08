# Ensayo de migración sobre copia de producción (2026-12-08)

Registro sin datos de negocio, personales ni credenciales. El detalle con cifras
reales queda fuera del repositorio, en el material privado del ensayo.

## Alcance
- Respaldo consistente (`pg_dump -Fc`) de PostgreSQL de producción, descargado
  sin escribir en el servidor; hash verificado en ambos extremos.
- Restauración en PostgreSQL 16 local, red Docker `--internal` (sin salida a
  internet). Sin worker, beat, Redis, web ni integraciones externas.
- Variables ficticias: clave Django aleatoria, integración del agente y metering
  apagados, sin claves de Mercado Pago ni del agente. Ninguna clave de
  producción se usó, inventó ni reemplazó.
- Producción no se tocó: sin migraciones, despliegues ni reinicios.

## Versiones
| Rol | Commit | Imagen (linux/amd64, construida fuera de EC2) |
|---|---|---|
| Candidata | `4c9716fe0857` (rama `fix/api-image-pricing-json`) | `mirubro-api:4c9716fe0857` `sha256:726fe6a27c53…` |
| Anterior (producción) | `4c7ebfe366ec` | `mirubro-api:4c7ebfe366ec` `sha256:7159170d1d3e…` |

## Migraciones
86 pendientes (200 → 286), aplicadas en **una** corrida con
`docker-entrypoint.sh migrate`: 0 errores; post-checks de base sin problemas;
`showmigrations` sin pendientes; `makemigrations --check` sin cambios.

| Corrida | Límite de memoria | Duración | Pico `memory.peak` del contenedor | OOM |
|---|---|---|---|---|
| Principal | sin límite | 196 s | 261 MiB (con caché de archivos) | no |
| Control | 300 MiB, sin swap | 241 s | 175 MiB | no |

PostgreSQL llegó a ~92 MiB. La CPU del contenedor estuvo cerca del 100 % casi
toda la corrida.

### Cifrado
- `merchant_payments.0002_encrypt_mp_tokens` necesita `MP_TOKEN_ENCRYPTION_KEY`
  **por cada conexión de Mercado Pago existente**. La copia no tenía ninguna,
  así que corrió sin clave. Si existe alguna al momento del corte, la migración
  falla sin la clave real.
- `merchant_payments.E001/E002` (clave ausente o inválida) son checks
  `deploy=True`: los corre `precheck`, no `migrate`.
- `leads.0001`/`0015` crean tablas vacías con restricción de valor cifrado; no
  necesitan clave para migrar.

### Migraciones de datos y reversibilidad
- `inventory.0010` crea una ubicación principal por negocio y le asigna el stock
  existente. Su reverso es `noop`: **no se vuelve atrás con `migrate`**.
- `treasury.0012` pasa a `per_payment` solo ventas con movimientos por línea de
  pago; en la copia no había ninguna (todas quedan `legacy_total`).
- También tienen datos: appointments 0012–0014, billing 0023 y 0027.

## Comparación antes/después
- Hash por tabla de las 117 tablas previas (solo columnas previas): idéntico en
  todas salvo los metadatos de Django (`auth_permission`, `django_content_type`,
  `django_migrations`).
- Agregados de negocios, ventas, ítems, pagos de caja, sesiones de caja,
  Tesorería (cuentas, movimientos, pagos, gastos fijos), stock, movimientos de
  stock y pedidos: idénticos.
- Estructura nueva: cada negocio tiene exactamente una ubicación principal
  activa. Ningún saldo quedó sin ubicación ni con ubicación de otro negocio. El
  stock por ubicación suma lo mismo que el stock por negocio anterior.
- La corrida con límite de memoria dio el mismo resultado. Solo difieren las
  marcas de tiempo de `django_migrations`.

## Recuperación
Se restauró el mismo respaldo en otra base descartable y se verificó con el
código de producción (`4c7ebfe`):
- 200 migraciones aplicadas, 0 pendientes; `check --database` sin problemas;
  `makemigrations --check` sin cambios.
- Se leyeron con el ORM, en transacción de solo lectura, los 109 modelos
  gestionados: 0 errores.
- Hash por tabla y agregados idénticos al respaldo.
- Hallazgo: la imagen de `4c7ebfe` construida fuera de EC2 no trae
  `generated/pricing.json`, y falla al cargar precios hasta montarlo (de solo
  lectura, del mismo commit). Un rollback con imagen debe contemplarlo.

## Pendiente para el corte real
1. **Memoria en EC2 no probada.** La medición en esta PC (CPU más rápida, sin
   competencia por RAM) no demuestra que alcance la t3.small: en el diagnóstico
   había ~305 MB disponibles y swap en uso. Hay que migrar con api, worker y beat
   detenidos (ventana de corte) o medir en una instancia equivalente. También
   hay que contar con que la duración en EC2 será mayor.
2. Verificar en el entorno de producción, sin mostrar valores, que
   `MP_TOKEN_ENCRYPTION_KEY` (y `AGENT_SECRET_ENCRYPTION_KEY` si se habilita la
   integración) estén definidas y sean válidas, con `precheck` antes de migrar.
   Volver a contar las conexiones de Mercado Pago en el respaldo del corte.
3. Tomar un respaldo nuevo en el corte, con la escritura cerrada. Este ensayo
   usa uno anterior.
4. El rollback es **restaurar el respaldo**, no `migrate` hacia atrás, porque
   `inventory.0010` no se revierte. Se pierde lo escrito después de reabrir (ver
   el paso 9 del runbook). La restauración en EC2 no se ensayó.
5. Trasladar las imágenes (`docker save`/`load`) y verificar ID y label en EC2.
   La imagen web no se construyó ni probó en este ensayo.
6. El recepcionista no forma parte de este ensayo.
