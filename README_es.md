# GemBridge

[English](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md) | [简体中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh.md) | [繁體中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh-TW.md) | [日本語](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ja.md) | **Español** | [한국어](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ko.md) | [Security Policy](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md) | [Changelog](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

GemBridge es un servidor MCP local (`/mcp`, OAuth 2.1 + Bearer) y gateway de tareas asíncronas (`/v1/*`, `/jobs`) que permite a clientes web en la nube como **Gemini Web**, **Claude Web** y **Meta Muse** trabajar directamente sobre tus repositorios locales por HTTPS.
No requiere dominio propio, usa solo 2 dependencias de Python (`starlette` y `uvicorn`) y unifica servidores MCP locales (`stdio`) y remotos (Streamable HTTP) tras un único punto de acceso.
Incluye instantáneas automáticas antes de cada modificación con reversión en un clic, cambio de perfiles de permisos en vivo, códigos de emparejamiento de un solo uso y una consola web local (`/ui`).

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

## Documentación completa

- Guía principal y ejemplos de configuración para clientes: [`README.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md)
- Política de proveedores y seguridad de cuentas: [`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)
- Federación multidispositivo y MCP remotos: [`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)
- Modo privado exclusivo en tailnet (`tailscale serve`): [`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)
- Registro de cambios: [`CHANGELOG.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)
