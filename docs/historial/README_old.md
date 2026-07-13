# PumpXia v1.1

Radar de pumps extremos en Bitunix Futures con alertas por Telegram.

**Estado:** modo seguro `ALERT_ONLY`. No abre operaciones reales.

## Qué cambia en v1.1

- `--test-telegram`: prueba si Telegram está bien configurado.
- `--debug-symbol`: diagnóstico detallado de una moneda.
- `HYBRID mode`: primero revisa mugres prioritarias y después completa con mercado general.
- `Short Score 0-100`: diferencia observación, candidato y setup fuerte.
- Volumen relativo 5m/15m.
- Guardado de señales en `data/signals.csv` para backtesting futuro.

## Instalación Windows PowerShell

```powershell
cd PumpXia
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
notepad .env
```

## Comandos útiles

```powershell
python app.py --test-telegram
python app.py --debug-symbol MEGAUSDT
python app.py --symbols
python app.py --once
python app.py
```

## Modos de símbolos

En `config.yaml`:

```yaml
bitunix:
  symbols_mode: HYBRID
```

- `WATCHLIST`: sólo las monedas cargadas en `watchlist`.
- `HYBRID`: primero `priority_watchlist`, luego el resto.
- `ALL`: todo el mercado USDT soportado por API.

Para pruebas rápidas:

```yaml
bitunix:
  symbols_mode: WATCHLIST
```

## Credenciales

Abrí `.env` y completá:

```env
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
BITUNIX_API_KEY=
BITUNIX_API_SECRET=
```

Para esta versión no necesitás Bitunix private keys porque sólo lee datos públicos.

## Interpretación de alertas

- 👀 Observación: hay pump, pero no setup limpio.
- 🟠 Candidato short: score alto y sin bloqueos duros.
- 🔴 Short setup fuerte: score muy alto; requiere revisión manual.

Nunca entrar si el precio vuelve a romper máximos. Usar stop loss.
