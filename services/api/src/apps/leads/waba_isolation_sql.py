"""PROD-14: regla VIGENTE de aislamiento por WABA y número (para la detección).

Lo usan la detección (`models.waba_isolation_violations`,
`check_whatsapp_waba_isolation`, chequeo programado) y la prueba de deriva que
compara la función instalada en la base con esta regla. La detección ejecuta
`VIOLATIONS_QUERY` directamente: es una consulta de solo lectura que no
depende de ninguna función creada por las migraciones, así que funciona antes
de aplicar 0022, después y con 0022 revertida.

PR 4.1: las migraciones NO importan este módulo. Cada migración que instala la
regla importa su versión fija e inmutable (`waba_isolation_rule_v1` para
0022). Para cambiar la regla:

  1. crear `waba_isolation_rule_v2.py` (nunca editar v1);
  2. crear una migración nueva que redefina las funciones de los triggers con v2;
  3. apuntar este módulo a v2 (`RULE_VERSION = 2`).

Así la detección y los triggers instalados por la última migración usan la
misma regla, y la migración histórica no cambia de comportamiento.
"""

from apps.leads.waba_isolation_rule_v1 import CLASSIFYING, RESERVING, VIOLATIONS_QUERY, channel_is_es

# Versión de la regla vigente = la que instala la última migración de aislamiento.
RULE_VERSION = 1
# Migración que instala la versión vigente en la base.
RULE_INSTALLED_BY = ('leads', '0022_waba_isolation_triggers')

__all__ = ['CLASSIFYING', 'RESERVING', 'VIOLATIONS_QUERY', 'channel_is_es', 'RULE_VERSION', 'RULE_INSTALLED_BY']
