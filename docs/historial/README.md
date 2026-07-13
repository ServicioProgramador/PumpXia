# PumpXia v1.4

Radar Pump/Dump para futuros USDT en Bitunix con alertas Telegram multiusuario y panel interactivo de settings.

## Cambios de v1.4

- Corrige el crash `400 Bad Request answerCallbackQuery` al tocar botones viejos o callbacks ya vencidos.
- El listener ya no se cae si Telegram rechaza `answerCallbackQuery`.
- El panel intenta actualizarse visualmente en el mismo mensaje usando `editMessageText`.
- Si Telegram no deja editar ese mensaje, manda un panel nuevo como fallback.
- Agrega botón `Actualizar panel`.
- Mantiene ejecución real bloqueada. Autopilot sigue siendo configuración para señales / futura fase PAPER / LIVE guarded.

## Instalación

```powershell
cd D:\Proyectos_2026\Proyectos\PumpXia_v1_4
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
notepad .env
```

## Comandos principales

```powershell
python app.py --test-telegram
python app.py --sync-telegram-users
python app.py --list-telegram-users
python app.py --telegram-settings
python app.py --poll-telegram
python app.py --show-settings
python app.py --debug-symbol MEGAUSDT
python app.py --once
python app.py
```

## Flujo recomendado

Terminal 1, listener de botones:

```powershell
python app.py --poll-telegram
```

Terminal 2, radar:

```powershell
python app.py
```

Desde Telegram podés escribir:

```text
/settings
```

El panel debería modificarse visualmente al tocar `Palanca +`, `Riesgo +`, `TP Default`, etc. Si el mensaje es viejo o Telegram no permite editarlo, PumpXia enviará un panel nuevo actualizado.

## Seguridad

Esta versión no abre operaciones reales. Para LIVE hacen falta todavía:

- Firma privada Bitunix.
- Validación de balance real.
- Modo paper trading.
- Confirmación manual o whitelist de símbolos.
- Stop loss obligatorio.
- Límite de pérdida diaria.
- Bloqueo por spread/depth.
- Registro de cada orden.
