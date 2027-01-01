<div align="center">

<img src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/logo.png?v=0.14.1" alt="GemBridge Logo" width="88" height="88" />

# GemBridge

[English](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md) | [简体中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh.md) | [繁體中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh-TW.md) | [日本語](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ja.md) | **Español** | [한국어](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ko.md) | [Security Policy](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md) | [Changelog](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

</div>

---

GemBridge es un servidor MCP local (`/mcp`, OAuth 2.1 + Bearer) y gateway de tareas asíncronas (`/v1/*`, `/jobs`) que permite a clientes web en la nube como **Gemini Web**, **Claude Web** y **Meta Muse** trabajar directamente sobre tus repositorios locales por HTTPS.
No requiere dominio propio, usa solo 2 dependencias de Python (`starlette` y `uvicorn`) y unifica servidores MCP locales (`stdio`) y remotos (Streamable HTTP) tras un único punto de acceso.
Incluye instantáneas automáticas antes de cada modificación con reversión en un clic, topología orbital arrastrable a 60fps en `/ui`, puente `stdio` local de 5 herramientas para IDEs (`gembridge mcp setup`), reemplazo atómico OAuth sin fugas y cambio de perfiles en vivo.

## Inicio rápido

Requiere Python 3.11+ y un túnel HTTPS (Tailscale Funnel o `cloudflared`):

```bash
# Ejecutar directamente sin instalación previa
uvx gembridge up --workspace /path/to/your/code

# Iniciar en modo de solo lectura (sin escrituras ni shell)
uvx gembridge up --workspace /path/to/your/code --read-only

# Modo Linux sin entorno gráfico / LAN / Tailscale (CIDR privados + acceso por token)
uvx gembridge up --workspace /path/to/your/code --ui-lan
```

La consola de control (`/ui`) y la pantalla de consentimiento OAuth son nativas en **español** y detectan automáticamente el idioma de tu navegador.

## Gemini Web: menos tarjetas de confirmación

Si Gemini Web te pide **Allow** a cada rato, normalmente es un ajuste del cliente de Google, no una falla del servidor. GemBridge no puede prometer cero confirmaciones en Gemini Web, porque esa decisión la toma Google en su cliente. Lo que sí puedes hacer es esto:

1. Entra en [gemini.google.com/customize/connectors](https://gemini.google.com/customize/connectors), abre tu conector **GemBridge**, luego **Available actions**, y cambia el grupo **Read only** de **Always ask** a **Always allow**.
2. Abre un chat nuevo e invoca el conector de forma explícita, por ejemplo `@Gembridge revisa mi espacio de trabajo local`.
3. Solo si entiendes el riesgo, puedes activar en `/ui` -> **Workspace** las marcas de solo lectura para todas las herramientas (`TASK_GATEWAY_MCP_READONLY_HINTS_ALL=1`). Con eso, Gemini también trata escritura y shell como **Read only** y puede dejar de pedir confirmación antes de ejecutarlas. No cambia lo que las herramientas pueden hacer en tu máquina; solo cambia lo que Gemini cree de ellas. Úsalo únicamente en un espacio de trabajo donde aceptes ese nivel de confianza, y lee antes la [política de proveedores](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md).

Aun con eso, Google puede mostrar una tarjeta ocasional por sus controles dinámicos de seguridad, sobre todo en modo Chat. Si necesitas aprobación automática bajo tu propio control, usa un cliente local como Claude Code, Cursor, VS Code o Gemini CLI, donde la regla de autoaprobación la defines tú en tu máquina.

### ¿Modo Chat con nivel de pensamiento High o modo Task?

| Situación | Qué conviene |
| :--- | :--- |
| Varios pasos seguidos: revisar muchos archivos, refactorizar, correr una tarea larga con menos interrupciones | **Task**, invocando `@Gembridge` de forma explícita |
| Ida y vuelta frecuente, controlando tú la profundidad: **Low** o **Medium** para consultas simples, **High** para arquitectura difícil o un bug duro | **Chat** |

En ambos modos ayuda trabajar con el perfil **Solo Lite** en `/ui` -> **Workspace** y pedir lecturas en lote (`files_search_batch`, `files_read_batch`) en vez de archivo por archivo: menos llamadas y menos tarjetas.

## Documentación completa

- Guía principal y ejemplos de configuración para clientes: [`README.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md)
- Política de proveedores y seguridad de cuentas: [`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)
- Federación multidispositivo y MCP remotos: [`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)
- Modo privado exclusivo en tailnet (`tailscale serve`): [`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)
- Registro de cambios: [`CHANGELOG.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)
