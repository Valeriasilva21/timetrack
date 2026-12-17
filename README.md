# Timetrack API

API de registro de horas (FastAPI + Supabase/Postgres) diseñada para conectarse después a un gestor de tareas y a una tiquera.

## Qué incluye

| Área | Endpoints |
|---|---|
| Proyectos y equipo | `GET/POST /v1/projects`, `GET/PATCH/DELETE /v1/projects/{id}`, `/v1/projects/{id}/members` |
| Registro manual | `GET/POST /v1/time-entries`, `GET/PATCH/DELETE /v1/time-entries/{id}` |
| Temporizador | `GET /v1/timer`, `POST /v1/timer/start`, `POST /v1/timer/stop` |
| Reportes | `GET /v1/reports/summary?from=&to=&group_by=project\|day\|user\|external_ref` |
| Integraciones | referencias externas, `GET /v1/external/{provider}/{kind}/{external_id}/time`, API keys y webhooks |
| Salud | `GET /health`, `GET /health/ready` |

Documentación interactiva (OpenAPI) en `/docs` fuera de producción.

### Garantías de robustez

- **Sin solapamientos**: un usuario no puede tener dos registros que se crucen en el tiempo. Lo valida la API y, en Postgres, una restricción `EXCLUDE USING gist` que también cubre condiciones de carrera.
- **Un único temporizador activo** por usuario: índice único parcial.
- **Fechas siempre con zona horaria**, guardadas en UTC con precisión de segundos. Las fechas sin zona se rechazan.
- **Errores uniformes**: `{"error": {"code", "message", "details", "request_id"}}`, y cabecera `X-Request-ID` en cada respuesta.
- **Webhooks fiables** (patrón outbox): el evento se guarda en la misma transacción que el cambio y se reintenta con backoff exponencial.
- **Autorización por recurso**: los recursos ajenos devuelven 404, sin revelar que existen. El dueño del proyecto puede ver, pero no editar, las horas de su equipo.
- **Esquema propio `timetrack`**: puede convivir con otras apps en el mismo proyecto Supabase sin tocar sus tablas (se elige con `DB_SCHEMA`).
- **Tablas cerradas a la Data API de Supabase**: el esquema no da permisos a `anon`/`authenticated` y RLS está activado sin políticas. Esta API es la única puerta de entrada.

## Interfaz web

La aplicación para el equipo está en [static/](static/): HTML, CSS y JS sin compilación. Se publica en GitHub Pages y habla directamente con Supabase.

- **Registro**: temporizador con descripción, proyecto, facturable y vínculo a tarea/ticket; registros manuales; lista de los últimos 14 días agrupada por día.
- **Proyectos**: crear, editar, archivar y gestionar el equipo.
- **Reportes**: por proyecto, día, tarea/ticket o persona, con exportación a CSV.
- **Integraciones**: consulta del tiempo invertido por tarea o ticket.

Inicio de sesión: correo y contraseña de Supabase Auth. Incluye aceptar invitaciones y recuperar la contraseña.

Para probarla en local, sirve la carpeta con `python3 -m http.server 8002 --directory static` y abre `http://127.0.0.1:8002/`. El antiguo modo demo (`demo.py`) solo sirve ya para explorar la API en `/docs`.

## Puesta en marcha

1. **Base de datos**: aplica la migración [supabase/migrations/20261217000000_time_tracking_core.sql](supabase/migrations/20261217000000_time_tracking_core.sql).
   - Con la CLI: `supabase link --project-ref <ref>` y luego `supabase db push`.
   - O pega el SQL en el *SQL Editor* del dashboard.
2. **Configuración**: copia `.env.example` a `.env` y rellena `DATABASE_URL` (cadena de conexión del pooler, con `postgresql+asyncpg://`) y `SUPABASE_URL`.
3. **Ejecutar**:

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

```bash
.venv/bin/uvicorn app.main:create_app --factory --reload
```

4. **Tests** (usan SQLite, no necesitan Supabase):

```bash
.venv/bin/python -m pytest -q
```

## Autenticación

- **Usuarios**: `Authorization: Bearer <access_token>` emitido por Supabase Auth. Se valida con las claves públicas del proyecto (JWKS, `RS256`/`ES256`). Si tu proyecto usa aún el secreto heredado `HS256`, define `SUPABASE_JWT_SECRET`. Solo se usa el claim `sub`; nunca `user_metadata`, que el usuario puede editar.
- **Integraciones servidor a servidor**: `X-API-Key: tt_...`, creada con `POST /v1/api-keys`. Solo se guarda su hash SHA-256 y se muestra una única vez. Por seguridad, las API keys no pueden crear otras keys ni gestionar webhooks: eso exige un token de usuario.

## Cómo integrar el gestor de tareas y la tiquera

El modelo es deliberadamente genérico: la API no conoce Jira, Linear ni tu tiquera. Cada registro de horas puede llevar **referencias externas**:

```json
{ "provider": "helpdesk", "kind": "ticket", "external_id": "TCK-42",
  "title": "Impresora caída", "url": "https://help.example.com/t/42" }
```

- `provider`: identificador libre del sistema (`jira`, `linear`, `mi-tiquera`…).
- `kind`: `task`, `ticket` u `other`.

**Desde la tiquera o el gestor de tareas hacia esta API:**

```bash
# Iniciar el temporizador sobre un ticket
curl -X POST $API/v1/timer/start -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"project_id":"<uuid>","external_refs":[{"provider":"helpdesk","kind":"ticket","external_id":"TCK-42"}]}'
```

```bash
# "Tiempo invertido" para mostrar en la ficha del ticket
curl $API/v1/external/helpdesk/ticket/TCK-42/time -H "X-API-Key: $KEY"
```

**Desde esta API hacia tus sistemas (webhooks):** suscríbete con `POST /v1/webhooks` a `time_entry.created`, `time_entry.updated`, `time_entry.deleted`, `timer.started` y `timer.stopped`. Cada envío lleva:

- `X-Timetrack-Event`: el tipo de evento.
- `X-Timetrack-Delivery`: un id único. Úsalo para deduplicar, porque los reintentos pueden repetir un envío.
- `X-Timetrack-Signature: t=<unix>,v1=<hex>`, donde `v1 = HMAC-SHA256(secret, "<t>.<cuerpo>")`.

Verificación en Python:

```python
import hmac, hashlib, time
def verify(secret: str, header: str, body: bytes, tolerance=300) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(","))
    if abs(time.time() - int(parts["t"])) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{parts['t']}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, parts["v1"])
```

Los envíos fallidos se reintentan hasta 8 veces, de 30 s a 6 h entre intentos. Se consultan en `GET /v1/webhooks/{id}/deliveries` y se reenvían con `POST .../retry`.

## Conexión con novaFlow (SAP Workload Hub)

Timetrack lee la planificación de [novaFlow](https://github.com/Valeriasilva21/sap-workload-hub). Las dos apps viven en el mismo proyecto de Supabase: novaFlow en el esquema `public` y Timetrack en `timetrack`. El flujo va en un solo sentido: Timetrack lee novaFlow y nunca escribe en él.

- **Vincular la cuenta:** cada persona elige una vez quién es en novaFlow, en el panel *Planificado esta semana* de **Registro**. Se guarda en `timetrack.member_links`, y un integrante solo puede vincularse a una cuenta.
- **Qué muestra el panel:** las asignaciones (`allocations`) de esa persona en la semana. Para cada interfaz enseña proyecto, tecnología, etapa y avance, las horas planificadas frente a las registradas, y la capacidad semanal.
- **Botón Iniciar:** arranca el temporizador en esa interfaz.
  - El registro queda vinculado como `novaflow · task · <id de la interfaz>`.
  - La primera vez crea en Timetrack el proyecto espejo del de novaFlow, con la función `timetrack.hub_project_for`, y añade a la persona como miembro.
  - Quien lo crea queda como dueño del proyecto y ve las horas del equipo en él.
- **Detalle técnico:** [supabase/migrations/20261218000000_novaflow_bridge.sql](supabase/migrations/20261218000000_novaflow_bridge.sql).

## Publicación en GitHub Pages (recomendada)

La interfaz ([static/](static/)) es estática y habla **directamente con Supabase**: no necesita servidor. Los permisos están en la base de datos como políticas RLS ([supabase/migrations/20261217010000_direct_client_access.sql](supabase/migrations/20261217010000_direct_client_access.sql)), probadas con usuarios simulados.

- Cada `push` a `main` que toque `static/` publica la web con [.github/workflows/pages.yml](.github/workflows/pages.yml).
- La URL es `https://<usuario>.github.io/timetrack/`.
- [static/config.js](static/config.js) lleva la URL del proyecto y la clave **publicable** de Supabase. Ambas son públicas por diseño; nunca pongas ahí la `service_role`.

Configuración única en Supabase (dashboard):

1. *Project Settings → Data API → Exposed schemas*: añade `timetrack`. **No** añadas `timetrack_private`.
2. *Authentication → URL Configuration*: pon la URL de Pages como **Site URL** y añádela a **Redirect URLs**. Así funcionan los enlaces de invitación y de cambio de contraseña.
3. *Authentication → Users*: invita a cada persona. Si solo entra tu equipo, desactiva *Allow new users to sign up*.

Con esta modalidad, las API keys y los webhooks quedan pendientes: necesitan código en servidor, por ejemplo Supabase Edge Functions. La API FastAPI de este repositorio sigue disponible para ese fin.

## Despliegue de la API (opcional: GitHub + Render + Supabase)

Solo hace falta para las integraciones servidor a servidor (API keys y webhooks).

El repositorio puede ser privado: la aplicación será pública igualmente.

1. **Supabase**
   - Crea el proyecto y aplica la migración: `supabase link --project-ref <ref>` y luego `supabase db push`, o pégala en el *SQL Editor*.
   - En *Authentication → Sign In / Providers* deja activado *Email*. Si solo debe entrar tu equipo, desactiva *Allow new users to sign up* e invita a cada persona desde *Authentication → Users*.
   - Copia la cadena de conexión del **pooler en modo transacción** (puerto 6543) y la **clave publicable**.
2. **GitHub**: sube este repositorio. Cada `push` a `main` ejecuta los tests y construye la imagen Docker ([.github/workflows/ci.yml](.github/workflows/ci.yml)).
3. **Render**: *New → Blueprint*, elige el repositorio. [render.yaml](render.yaml) crea el servicio y te pide:
   - `DATABASE_URL`: la cadena del pooler. Vale tal cual la muestra Supabase (`postgresql://...`); la app añade el driver.
   - `SUPABASE_URL`: `https://<ref>.supabase.co`.
   - `SUPABASE_PUBLISHABLE_KEY`: la clave publicable. **Nunca** la `service_role`: la app se niega a arrancar si detecta una.
4. Abre la URL que te da Render (`https://timetrack-xxxx.onrender.com`). Para un dominio propio, añádelo en *Settings → Custom Domains* de Render y en *Authentication → URL Configuration* de Supabase.

En producción (`ENVIRONMENT=production`):

- No hay modo demo ni `/docs`.
- La app no arranca si falta la configuración de Supabase, si la base no es Postgres, si se permiten webhooks por http o si la clave publicable es en realidad secreta.

El plan *free* de Render se duerme tras 15 minutos sin uso; la primera visita después tarda unos segundos. Para uso diario del equipo, usa *Starter*.

Las versiones exactas de las dependencias están fijadas en [requirements.lock](requirements.lock) y se usan en Docker y en CI.

## Estructura

```
app/
  main.py          app factory, middleware, health
  config.py        configuración por variables de entorno
  db.py            motor async (asyncpg, compatible con el pooler de Supabase)
  auth.py          JWT de Supabase y API keys
  models.py        modelos SQLAlchemy (reflejo de la migración)
  schemas.py       contratos de entrada y salida (Pydantic)
  services.py      reglas de negocio (permisos, solapamientos, temporizador)
  webhooks.py      outbox, firma y despachador
  errors.py        formato de error uniforme
  routers/         projects, time_entries, reports, integrations
supabase/migrations/  esquema de producción (fuente de verdad)
tests/             suite de integración (22 tests)
```

## Límites conocidos y siguientes pasos

- Los reportes agrupan por **día UTC**. Si tu equipo trabaja en otra zona horaria, añade un parámetro `tz`.
- El despachador de webhooks corre dentro del proceso de la API. Con varias réplicas funciona, gracias a `FOR UPDATE SKIP LOCKED`, pero a gran escala conviene moverlo a un worker aparte.
- El filtro anti-SSRF de webhooks bloquea IPs privadas literales, pero no resuelve DNS. Para producción estricta, sal a internet a través de un proxy de salida.
- No hay rate limiting en la app. Ponlo en el gateway o proxy (Cloudflare, nginx, etc.).
- Los tests corren sobre SQLite. La restricción de solapamiento de Postgres y los triggers solo se prueban de verdad contra Supabase.
