# salud-pipeline

Pipeline personal para centralizar datos de salud de Android en una base propia y consultarlos con Claude.

Ni Huawei Health ni Fitia ofrecen una API pública para uso personal. El único punto donde coinciden sus datos es **Health Connect**, la capa de salud de Android. Este proyecto toma los datos desde ahí, los guarda en SQLite con su origen y los expone en solo lectura para análisis.

## Arquitectura

```
Huawei Watch GT 2 ─► Huawei Health ─► Health Sync ─┐
Fitia (nutrición) ─────────────────────────────────┤
Contador de pasos de Android ──────────────────────┼─► Health Connect ─► HC Webhook (app Android)
                                                                               │
                                                     POST JSON + X-API-Key ────┘
                                                                ▼
                                                     receptor/  (HTTP → SQLite)
                                                                ▼
                                                           health.db
                                                                ▲
                                                     mcp/  (solo lectura, por SSH)
                                                                ▲
                                                          Claude Desktop
```

## Componentes

| Carpeta | Qué hace | Estado |
|---|---|---|
| [`receptor/`](receptor/) | Servidor HTTP que recibe el webhook, valida la clave y guarda los registros en SQLite | En uso |
| `mcp/` | Servidor MCP de solo lectura que permite a Claude consultar la base | En uso en mi homelab; el código todavía no está publicado en este repo |

Los dos comparten el mismo esquema de base de datos, por eso irán en el mismo repo: un cambio en las vistas se hace en un solo PR.

## Inicio rápido

Para probar el receptor sin Docker ni teléfono basta con Python 3 en Linux:

```bash
git clone https://github.com/Yocq/salud-pipeline.git
cd salud-pipeline/receptor
API_KEY=$(openssl rand -hex 32) DB_PATH=./health.db python3 app/receiver.py
```

En otra terminal:

```bash
curl -s http://localhost:8080/health
# {"status": "ok", "records": 0, "last_payload": null}

curl -s -o /dev/null -w '%{http_code}\n' -X POST http://localhost:8080/webhook -d '{}'
# 401: falta la clave
```

Para recibir datos reales hace falta configurar el teléfono: los pasos están en [`receptor/`](receptor/#configuración-de-hc-webhook).

## Requisitos externos

- **Health Sync** (`nl.appyhapps.healthsync`), para llevar los datos de Huawei Health a Health Connect. Tiene una semana de prueba gratis; después hay que pagar una licencia única o una suscripción semestral (la licencia única costó CLP 4.200 en Chile en diciembre de 2026).
- **HC Webhook** ([mcnaveen/health-connect-webhook](https://github.com/mcnaveen/health-connect-webhook)): la versión estable de Google Play es de pago y la beta de GitHub es gratuita. Los detalles están en [`receptor/`](receptor/#requisito-hc-webhook).

## Despliegue

Este repo contiene el código y su diseño. Cómo está desplegado en mi homelab (host, red, permisos y respaldos) está en [homelab-docs](https://github.com/Yocq/homelab-docs/tree/main/services/receptor-salud).

## Privacidad

El repo no contiene datos. `.env`, la base de datos y los respaldos están en `.gitignore`.
