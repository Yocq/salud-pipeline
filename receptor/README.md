# Receptor

Servidor HTTP que recibe los datos que la app **HC Webhook** exporta desde Health Connect y los guarda en SQLite.

## Requisito: HC Webhook

El receptor no lee Health Connect por sí mismo. Depende de la app Android [HC Webhook](https://github.com/mcnaveen/health-connect-webhook) (`com.hcwebhook.app`), un proyecto de terceros que se distribuye por dos canales:

| Canal | Costo | Características |
|---|---|---|
| **Estable** (Google Play / App Store) | De pago, compra única (USD 14,99 en Google Play; en Chile, CLP 5.100 en diciembre de 2026. El precio varía por país) | Versiones probadas, con soporte a largo plazo |
| **Beta** (APK de GitHub Releases, vía Obtainium) | Gratis | Funciones nuevas primero, con más cambios entre versiones |

- El código de HC Webhook es **AGPL-3.0**. Este repo no incluye ni modifica ese código: solo recibe sus peticiones HTTP, así que la licencia no impone obligaciones sobre él.
- El receptor se escribió contra el formato documentado del payload (`docs/webhook.md` del proyecto) vigente en diciembre de 2026. Si una versión nueva lo cambia, sobre todo en el canal beta, el receptor puede dejar de reconocer campos. Como guarda cada payload crudo, esos datos se pueden reprocesar después de actualizar el código.

## Archivos

```
receptor/
├── README.md
├── Dockerfile        # python:3.13-slim + tzdata, usuario app (uid 1000)
├── .env.example      # API_KEY y LOCAL_TZ
└── app/
    └── receiver.py
```

## Diseño

- **Sin dependencias externas.** Usa solo la librería estándar de Python. La imagen queda pequeña y no hay paquetes que actualizar.
- **Usuario sin privilegios.** El proceso corre como uid `1000`, no como root. Por eso la carpeta montada en `/data` tiene que pertenecer a ese uid.
- **Autenticación por cabecera.** Cada `POST /webhook` debe traer `X-API-Key`; si no la trae, responde `401`. Además, se niega a arrancar si la clave tiene menos de 24 caracteres, para que nunca corra con la clave de ejemplo.
- **Idempotente.** HC Webhook reenvía datos por reintentos, ediciones y envíos tardíos. Cada registro tiene una clave estable (`metadata.id` + instante), así que un reenvío actualiza la fila en vez de duplicarla.
- **Borrados marcados, no eliminados.** Si un registro se borra en Health Connect, la fila queda con `deleted_at` y las vistas la excluyen.
- **Payload crudo guardado.** Cada POST se almacena tal cual llega. Si más adelante interesa un campo nuevo, se puede reprocesar sin volver a pedir los datos al teléfono.
- **Origen en cada fila.** Se guarda `metadata.data_origin` (la app que escribió el dato). La deduplicación entre fuentes se resuelve **al consultar**, no al guardar, porque decidir qué fuente vale más es una regla de análisis que puede cambiar.
- **SQLite en modo WAL.** Permite leer mientras el receptor escribe.

## Configuración

| Variable | Uso |
|---|---|
| `API_KEY` | Clave que debe venir en `X-API-Key`. Mínimo 24 caracteres; se recomienda `openssl rand -hex 32` |

El contenedor escucha en el puerto `8080` y guarda la base en `/data/health.db`. La zona horaria se configura con `LOCAL_TZ` (por defecto `America/Santiago`).

## Endpoints

| Método | Ruta | Uso |
|---|---|---|
| `GET` | `/health` | `{"status": "ok", "records": N, "last_payload": "<ISO 8601>"}`. Pensado para el healthcheck |
| `POST` | `/webhook` | Recibe el JSON de HC Webhook. Requiere `X-API-Key` |

## Vistas

La base incluye vistas listas para consultar:

- `v_sources`: qué app escribe cada tipo de dato, con cuántas filas y en qué rango de fechas. Es la primera consulta cuando aparece una fuente nueva.
- `v_steps_daily` y otras de nutrición diaria, sueño con fases, frecuencia cardíaca y ejercicio.

Para listarlas: `sqlite3 health.db ".tables"`.

## Configuración de HC Webhook

1. Conceder permisos de lectura: pasos, distancia, calorías activas y totales, sueño, FC, FC en reposo, SpO₂, VFC, ejercicio, nutrición e hidratación, y peso. Aceptar también el **acceso en segundo plano**; sin él, la sincronización programada no puede leer nada.
2. URL `http://<host>:<puerto>/webhook`, formato JSON, cabecera `X-API-Key`. Probar con **Test**.
3. Resolución **Full** para pasos, distancia y calorías. Con buckets agregados, Health Connect envía totales **sin origen** y ya no se puede separar el reloj del teléfono.
4. **5 min** para FC, SpO₂ y VFC; hora local; sincronización cada **60 min**.
5. En capas de Android agresivas con la batería (HyperOS, MIUI, etc.), tanto para HC Webhook como para Health Sync: inicio automático activado, batería sin restricciones y la app bloqueada en recientes.

| Resultado | Causa probable |
|---|---|
| `200` | Correcto |
| `401` | Clave mal pegada (espacio o salto de línea al final) |
| Timeout o error de conexión | El teléfono no alcanza el host (fuera de la red o sin VPN) |
| `400` con bytes ilegibles en los logs | La URL quedó con `https://` y el puerto solo habla HTTP |

## Orígenes de datos

Health Connect mezcla varias apps que escriben el mismo tipo de dato, así que **nunca hay que sumar filas de orígenes distintos**.

| `data_origin` | Qué es | Uso |
|---|---|---|
| `nl.appyhapps.healthsync` | Reloj vía Health Sync: pasos, FC, sueño, ejercicio, peso | Fuente principal de actividad |
| `com.nutrition.technologies.Fitia` | Comidas con macros e hidratación | Única fuente de nutrición |
| `com.android.healthconnect.phone.<hash>` | Contador de pasos integrado de Android | Respaldo solo para días sin reloj |
| `com.google.android.apps.fitness` | Google Fit | Excluido |
| `NULL` (agregado sin origen) | Datos recibidos con resolución agregada | Excluir con `data_origin IS NULL` |

## Limitaciones

- **Solo HTTP.** El receptor no implementa TLS. Está pensado para una red privada o una VPN, o para ir detrás de un proxy inverso con certificado.
- **Sin rotación de payloads crudos.** La tabla crece de forma indefinida. Con el volumen actual no es un problema, pero falta una política de retención.
- **Sin tests automatizados en el repo.** Se probó con payloads sintéticos (autenticación, reenvíos, ediciones, borrados y JSON inválido) y después con datos reales, pero esas pruebas no están versionadas.
