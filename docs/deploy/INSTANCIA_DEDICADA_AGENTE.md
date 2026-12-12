# Instancia del agente dedicada a un negocio

`AgentInstance.dedicated_business` (migración `leads.0018`). Vacío = instancia
**compartida** (comportamiento de siempre). Con valor = instancia **dedicada**: solo
opera canales de ese negocio. Se usa cuando el despliegue del agente lleva
credenciales propias de un cliente (por ejemplo su proyecto de OpenAI), donde
un nombre de instancia distinto no aísla nada.

## Qué se hace cumplir

| Punto | Comportamiento en una dedicada |
|---|---|
| Cambio de alcance | Solo `provision_agent --dedicated-business-id N` / `--shared-instance`, con la fila de la instancia bloqueada (`FOR NO KEY UPDATE`). Se rechaza si hay canales, activos o desactivados, de otro negocio (`agent_instance_scope_conflict`). En el admin de Django es de solo lectura |
| Alta o reasignación de canales | Vinculación asistida/Embedded Signup (antes de Meta y otra vez bajo lock), `provision_agent --business-id` y `AgentChannel.save()` (al crear o al cambiar instancia/negocio, con el mismo lock) rechazan otro negocio (`agent_instance_business_mismatch`) |
| Uso por el agente | Una inconsistencia se niega y se registra (`agent_instance_scope_inconsistent`): credencial de WhatsApp, configuración, lead sync y contexto de turnos → `channel_disabled`; autorización de IA → `unsafe_conversation_context`; telemetría → `channel_not_authorized` |
| Desactivar un canal inconsistente | Permitido (`update_fields=['is_active', 'deactivated_at']`) |

Dedicar una instancia y crear o reasignar canales en ella se serializan por el
lock de la fila: la segunda transacción espera a la primera y ve su resultado
(cubierto por `ScopeRaceTests`, con dos conexiones reales).

Verificación (debe devolver 0 filas):

```sql
select c.id, c.business_id, i.external_id
  from leads_agentchannel c join leads_agentinstance i on i.id = c.agent_instance_id
 where i.dedicated_business_id is not null and c.business_id <> i.dedicated_business_id;
```

## Volver a una imagen sin aislamiento: falla cerrada

Una imagen anterior a `leads.0018` ignora `dedicated_business`: trataría la
instancia como compartida. Por eso, **antes** de cambiar de imagen, la instancia
dedicada se deja inoperable de una forma que la imagen anterior sí respeta.

Con la imagen ACTUAL (la que aplica el aislamiento) todavía corriendo, en este
orden:

1. Detener el bot dedicado y quitar su contenedor:
   `bash infra/recepcionista/deploy.sh stop` (falla si queda alguno corriendo).
2. Suspender la instancia (por cada instancia dedicada):
   `python manage.py provision_agent --external-id <X> --suspend-instance`.
   Pone `is_enabled=False` y revoca **todas** sus credenciales HMAC (la
   revocación es definitiva). La imagen anterior ya rechaza ambas cosas en la
   autenticación (`instance_disabled`, `credential_revoked`) y la vinculación
   asistida no crea canales en una instancia deshabilitada.
3. Comprobar (0 filas en las dos):
   ```sql
   select external_id from leads_agentinstance where dedicated_business_id is not null and is_enabled;
   select c.key_id from leads_agentcredential c join leads_agentinstance i on i.id = c.agent_instance_id
    where i.dedicated_business_id is not null and c.status <> 'revoked';
   ```
4. Si `WHATSAPP_LINK_AGENT_INSTANCE_ID` apunta a una dedicada, quitarlo (la
   vinculación falla cerrada con `agent_instance_not_configured`).
5. Recién entonces cambiar de imagen. **No** revertir `leads.0018`: la columna
   nullable es compatible con el código anterior y conserva la dedicación.

Mientras corra la imagen anterior, reabrir la instancia exigiría dos acciones
manuales deliberadas (rehabilitarla en el admin y crear una credencial nueva):
**prohibidas**. No correr `deploy.sh deploy/restart` del bot dedicado.

## Reactivar (solo con una versión que aplique el aislamiento)

1. Desplegar una imagen que incluya este cambio y verificar:
   `python manage.py showmigrations leads` muestra `[X] 0018_agent_instance_dedicated_business`
   y `python manage.py provision_agent --help` lista `--resume-instance`.
2. `python manage.py provision_agent --external-id <X> --resume-instance`:
   rechaza (`agent_instance_scope_inconsistent`) si quedó algún canal de otro
   negocio; si pasa, rehabilita la instancia. No revive credenciales.
3. Credencial nueva (key_id nuevo, secreto oculto por stdin):
   `python manage.py provision_agent --external-id <X> --key-id <X-k2> --secret-stdin`.
4. Cargar `MIRUBRO_AGENT_KEY_ID`/`MIRUBRO_AGENT_SECRET` nuevos en el entorno del
   bot, `deploy.sh check-secrets`, consulta de verificación (0 filas) y
   `deploy.sh deploy <tag>`.

### Si `--resume-instance` rechaza: corregir el canal ajeno

La validación cuenta también los canales **desactivados**: la historia de un
canal (leads, ejecuciones y telemetría de IA) se resuelve sobre él aunque esté
inactivo. Por eso **desactivar el canal ajeno no alcanza**, y tampoco se borra.
La única corrección admitida es moverlo a una instancia que sirva a su propio
negocio, conservando su historia:

1. Identificar los canales ajenos (consulta de verificación de arriba) y
   desactivar los que sigan activos, por el procedimiento habitual (panel de
   Mi Rubro o desactivación de emergencia).
2. Elegir la instancia destino: una compartida o una dedicada **al negocio del
   canal**. Nunca la dedicada de origen vuelta compartida.
3. Reasignar cada canal (personal de plataforma; motivo obligatorio):
   ```
   python manage.py provision_agent --reassign-channel <uuid-del-canal> \
     --to-instance <external_id destino> --reason "<motivo>" --actor-email <ops@…>
   ```
   En una sola transacción, con locks de ambas instancias en orden fijo:
   - rechaza un canal activo (`agent_channel_still_active`) y un destino que no
     sirva a su negocio (`agent_instance_business_mismatch`);
   - registra `AGENT_CHANNEL_INSTANCE_REASSIGNED` en la auditoría (negocio del
     canal, número, instancia y dedicación de origen y destino, motivo, fecha de
     desactivación); sin auditoría no hay cambio;
   - el canal conserva id, número, evidencia y leads. Los estados de lead, las
     ejecuciones y la telemetría de IA conservan la instancia que efectivamente
     los procesó.
4. Repetir la consulta de verificación (0 filas) y `--resume-instance`.

`--shared-instance` **no** es una forma admitida de destrabar la reactivación:
dejaría la instancia, y la credencial del cliente, disponible para cualquier
negocio.
