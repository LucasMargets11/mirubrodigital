# PROD-14 PR 3: propuesta de cambios a `/privacidad`

**Estado:** borrador para revisión. La página publicada (`apps/web/src/app/(marketing)/privacidad/_data.tsx`) **no se modificó**. Cada texto marcado con **[REVISIÓN LEGAL]** o **[APROBACIÓN]** necesita una decisión antes de publicarse.

**Reglas aplicadas:**
- Solo se describe lo que está implementado.
- No se inventan razón social, CUIT, domicilio ni condiciones contractuales: Mi Rubro todavía no está constituida.
- Se mantiene el correo de contacto actual.

## 1. Diagnóstico de la página actual

- **Alcance:** solo menciona Gestión Comercial, Menú QR y QR para reseñas. No menciona la Recepcionista IA, WhatsApp, conversaciones ni contactos de clientes finales.
- **«Datos provistos por clientes»:** cubre en forma genérica a los comercios como responsables de los datos de sus clientes. Sirve de base, pero no menciona los mensajes de WhatsApp.
- **«Compartición» y «Terceros»:** no nombran a Meta (WhatsApp Business Platform) ni al proveedor de IA (OpenAI), que hoy reciben datos cuando la recepcionista atiende.
- **No describe:** el almacenamiento de credenciales de integración, la desconexión ni las solicitudes de eliminación de datos desde Meta.
- **Fecha:** `PRIVACY_LAST_UPDATED` se actualiza al publicar.

## 2. Corrección sobre la Marketing Messages API

En la documentación de Meta (verificada el 2026-12-21), la Marketing Messages API **no se incluye automáticamente**: es un producto opcional que se elige en la configuración de Login for Business.

- Mi Rubro no la usa.
- Este PR no la habilita y no amplía el alcance a campañas.

**[APROBACIÓN]** Si en el panel de la app figura agregada, la recomendación es quitarla de la configuración de Embedded Signup. Si se decide mantenerla, la política **no** debe afirmar que se envían mensajes de marketing. Propuesta de texto, solo si se mantiene:

> Mi Rubro no envía mensajes de marketing por WhatsApp en nombre de los comercios. Si en el futuro se ofrece esa función, se informará en esta política antes de activarla.

## 3. Textos propuestos

### 3.1 Alcance (agregar al párrafo actual)

> También aplica a la Recepcionista IA, que atiende por WhatsApp a los clientes de los comercios que la contratan, y a la integración con WhatsApp Business.

### 3.2 Sección nueva: «Recepcionista IA e integración con WhatsApp Business» (después de «Datos provistos por clientes»)

> **Qué es.** La Recepcionista IA responde mensajes de WhatsApp en nombre de un comercio que la contrató, usando el número de WhatsApp Business que ese comercio conectó a Mi Rubro.
>
> **Cómo se conecta.** El comercio conecta su cuenta desde Mi Rubro mediante el proceso oficial de Meta. Al hacerlo, autoriza a Mi Rubro a enviar y recibir mensajes por ese número. Mi Rubro no accede a la contraseña de Facebook ni al perfil personal de quien hace la conexión. En algunos casos, el equipo de Mi Rubro hace la conexión junto con el comercio.
>
> **Qué datos se tratan.**
> - De la cuenta del comercio: identificadores de la cuenta de WhatsApp Business y del número, número visible y nombre verificado, y el estado de la conexión.
> - De los clientes del comercio que escriben: número de teléfono, nombre de perfil de WhatsApp, contenido de los mensajes y los datos que la persona comparte en la conversación (por ejemplo, para pedir un turno).
>
> **Para qué.** Para responder las consultas, registrar los contactos y solicitudes (leads) del comercio, coordinar turnos cuando el comercio usa esa función y avisarle al comercio cuando una conversación necesita atención humana. Los datos de los clientes de un comercio se usan solo para ese comercio.
>
> **Quién es responsable.** El comercio es responsable de los datos de sus clientes y de informarles que usa un asistente automático. Mi Rubro los trata por cuenta del comercio para prestar el servicio. **[REVISIÓN LEGAL: encuadre responsable/encargado según la Ley 25.326 y la redacción de los Términos]**

### 3.3 Proveedores (reemplazar o ampliar «Compartición» y «Servicios de terceros»)

> Para prestar la Recepcionista IA intervienen:
> - **Meta Platforms (WhatsApp Business Platform):** transporta los mensajes entre los clientes y el número del comercio.
> - **OpenAI:** genera las respuestas automáticas a partir del contenido de la conversación y de la configuración del comercio.
> - Proveedores de infraestructura donde se alojan los servicios de Mi Rubro.
>
> Cada proveedor trata los datos según sus propias condiciones. **[REVISIÓN LEGAL: confirmar condiciones de OpenAI aplicables (uso para entrenamiento, retención) y transferencia internacional; nombrar al proveedor de infraestructura solo si se aprueba]**

### 3.4 Seguridad (agregar)

> Las credenciales que Meta entrega para operar un número se guardan cifradas y solo se usan para enviar y recibir mensajes de ese comercio. Cuando un comercio desconecta su número, Mi Rubro deja de usar esa credencial y la descarta. Desconectar no retira los permisos que el comercio otorgó en su cuenta de Meta: eso lo hace el comercio desde Meta.

*Base técnica:* cifrado Fernet (`AGENT_SECRET_ENCRYPTION_KEY`), descarte al terminar la desconexión y credencial entregada al agente bajo pedido firmado, sin caché.

### 3.5 Sección nueva: «Desconexión de WhatsApp y eliminación de datos»

> **Desconectar.** El dueño o un administrador del comercio puede desconectar su número desde Mi Rubro (Mi agente → WhatsApp). La Recepcionista IA deja de recibir y responder por ese número. Desconectar no elimina la cuenta de WhatsApp Business, el número ni las conversaciones en WhatsApp. Las conversaciones y los leads ya registrados en Mi Rubro se conservan **[APROBACIÓN: plazo de conservación]**.
>
> **Si se quita el acceso desde Meta.** Si el comercio retira a Mi Rubro desde su cuenta de Meta, Mi Rubro deja de operar ese número.
>
> **Solicitudes de eliminación desde Facebook.** Si pediste desde Facebook que eliminemos tus datos, te damos un código para consultar el estado en mirubro.com/privacidad/eliminacion-de-datos. Mi Rubro no guarda datos de tu perfil personal de Facebook, pero eso no alcanza para saber si guarda otros datos tuyos (por ejemplo, conversaciones con un comercio): por eso cada solicitud queda en revisión y el estado lo indica **[APROBACIÓN: quién revisa y en qué plazo]**. Si sos cliente de un comercio y querés que se eliminen tus conversaciones, escribinos o pedíselo al comercio **[APROBACIÓN: procedimiento y plazo de respuesta]**.

### 3.6 Conservación (agregar) **[APROBACIÓN: requiere política de retención]**

> Las conversaciones y los contactos de la Recepcionista IA se conservan mientras el comercio mantenga el servicio y por [PLAZO] después de la baja, salvo que una obligación legal exija conservarlos más tiempo.

No se debe publicar hasta definir [PLAZO] y tener implementado el borrado que lo cumpla.

## 4. Decisiones pendientes

1. Encuadre legal responsable/encargado y redacción de los Términos. **[REVISIÓN LEGAL]**
2. Condiciones de OpenAI y transferencia internacional. **[REVISIÓN LEGAL]**
3. Política de retención (plazos por categoría) y procedimiento de borrado a pedido. **[APROBACIÓN]** Sin esto no se publica 3.6 ni el plazo de 3.5.
4. Marketing Messages API: quitarla del panel o mantenerla sin uso. **[APROBACIÓN]**
5. Razón social, CUIT y domicilio: siguen como TODO interno hasta la constitución.


## PR 3.1

- Sigue siendo **borrador**. No se publica.
- La matriz de categorías de datos, con atención a comercios de salud, está en `PROD14_PR3_1_MATRIZ_DATOS_RETENCION.md`. Ningún plazo de las secciones 3.5 y 3.6 se completa sin las decisiones marcadas allí.
