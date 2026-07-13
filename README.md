# PumpXia

**Sistema personal de análisis de trading de cripto** — futuros USDT perpetuos en
Bitunix. Escanea cientos de símbolos, aplica análisis Smart Money Concepts (SMC)
y genera señales auditables con entrada, objetivos y stop, para asistir la
decisión humana.

> **Qué es y qué no es.** PumpXia es una **herramienta de análisis y decisión**,
> no un bot que garantiza ganancias. El sistema propone; **el criterio humano
> valida y decide — esto no es opcional, es parte del diseño.** Los backtests del
> proyecto demostraron que las señales operadas de forma 100% mecánica no tienen
> ventaja estadística; el valor aparece cuando un operador con criterio filtra las
> señales usando contexto que ninguna regla captura (estado de BTC, lectura en
> TradingView, momento de mercado, noticias). PumpXia es el copiloto que hace el
> análisis pesado; el piloto sos vos. Nada de esto es asesoría financiera.

---

## Estado actual

- **Modo:** `LIVE_GUARDED` — señal → aprobación humana → orden. Sin ejecución
  automática a ciegas.
- **Enfoque:** semi-discrecional. El scanner filtra el ruido de cientos de
  símbolos y arma la tesis técnica; una persona valida cada señal antes de operar.
- **En medición:** si el criterio humano (mesa de validación) mejora la
  expectancy frente al sistema solo. Es la hipótesis abierta más prometedora.

## Por qué la validación humana es obligatoria

Este proyecto se backtesteó con rigor sobre cientos de días y miles de casos. La
conclusión, documentada honestamente en `AGENT.md`, es clara: **las señales
operadas de forma puramente mecánica no tienen edge rentable.** Eso no significa
que el sistema no sirva — significa que fue diseñado para un flujo distinto:

- El sistema **detecta y analiza** (estructura SMC, niveles, contexto) — el trabajo
  pesado que a un humano le llevaría horas sobre cientos de símbolos.
- El humano **valida y decide** — aportando lo que ninguna regla mecánica capta:
  el estado de la cripto madre (BTC), la lectura en TradingView, el momento macro,
  el sentido común de "esto no me cierra".

La hipótesis abierta y en medición es exactamente esa: **¿el criterio humano sobre
las señales del sistema produce una ventaja real?** La `mesa_validacion.html` existe
para responderlo con datos, no con ilusión. Operar PumpXia sin esa capa de decisión
humana es usar la herramienta a medias — y los datos dicen que a medias, pierde.

## Documentación

Este README es la portada. El detalle vive en dos documentos:

- **[`AGENT.md`](AGENT.md)** — Mapa de alto nivel: qué es, arquitectura, los
  principios de trabajo, y el **registro honesto de hipótesis probadas** (qué se
  testeó y qué dijeron los datos). Leer esto antes de proponer cambios.
- **[`DEVELOPER.md`](DEVELOPER.md)** — Guía técnica: el flujo de una señal del
  scan a Telegram, y cómo agregar y backtestear una hipótesis nueva.

---

## Instalación (Windows PowerShell)

```powershell
cd D:\Proyectos_2026\Proyectos\PumpXia
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
notepad .env   # completar credenciales (ver abajo)
```

### Credenciales

Abrí `.env` y completá las claves de API de Bitunix y el token del bot de
Telegram. **Nunca subas el `.env` a Git** (ya está en `.gitignore`).

```text
BITUNIX_API_KEY=...
BITUNIX_API_SECRET=...
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

---

## Uso

### Scanner en vivo (señales a Telegram)

```powershell
# Terminal 1 — listener de botones de Telegram:
python app.py --poll-telegram

# Terminal 2 — radar:
python app.py
```

### Dashboard (Streamlit)

```powershell
streamlit run dashboard.py
```

### Mesa de validación (decisión semi-discrecional)

Abrir `mesa_validacion.html` en el navegador (doble clic). Carga señales, permite
aprobar/descartar con criterio, registra resultados y mide si el ojo humano
mejora la expectancy. **Independiente de Streamlit.**

### Backtesting

```powershell
# Comparar reglas de salida sobre datos reales:
python -m backtest.runner --preset majors --interval 5m --compare-exits

# Diagnóstico (por qué no confirma señales):
python -m backtest.runner --preset majors --interval 5m --diag
```

Ver `DEVELOPER.md` para todos los modos y cómo agregar hipótesis.

### Comandos útiles

```powershell
python app.py --test-telegram          # probar configuración de Telegram
python app.py --sync-telegram-users    # sincronizar usuarios
python app.py --telegram-settings      # panel de settings
python app.py --debug-symbol MEGAUSDT  # diagnóstico de un símbolo
python app.py --once                   # un solo ciclo de escaneo
python app.py --show-settings          # ver configuración activa
```

---

## Estructura del proyecto

```
PumpXia/
├── app.py                    # Orquestador del scanner (build_audit_row)
├── dashboard.py              # Dashboard Streamlit
├── mesa_validacion.html      # Panel semi-discrecional (independiente)
├── config.yaml               # Configuración
├── core/                     # Motores de análisis
│   ├── smc_engine.py         #   SMC: BOS, CHoCH, OB, liquidez, premium/discount
│   ├── entry_confirmation_engine.py  # Gate de confirmación
│   ├── extreme_reversal_engine.py    # Radar de reversión (contexto, no opera)
│   ├── technical_engine.py   #   EMA/RSI/MACD/ADX/VWAP
│   ├── precision_tracker.py  #   Tracking MFE/MAE, TP/SL, PnL neto
│   └── ...
├── trade/                    # Objetivos y ejecución
│   ├── objective_engine.py   #   SL + OBJ1/2/3
│   ├── structure_exit_engine.py      # Gestión de salida
│   └── ...
├── backtest/                 # Motor de backtest (sin lookahead)
│   ├── walk_forward.py       #   Simulación vela a vela
│   ├── metrics.py            #   Expectancy, drawdown, veredicto
│   ├── runner.py             #   CLI con modos de comparación
│   └── accumulation_detector.py  # Detector de acumulación (hipótesis testeada)
├── AGENT.md                  # Mapa de alto nivel + hipótesis probadas
└── DEVELOPER.md              # Guía técnica (flujo de señal, agregar hipótesis)
```

---

## Conceptos clave

- **R-multiple:** 1R = distancia entrada→SL. Todo se mide en múltiplos de R.
- **Expectancy:** `(win% × R_ganado) − (loss% × R_perdido)`. **Es la única métrica
  que decide si un sistema gana. El win rate solo no alcanza.**
- **SMC:** BOS (continuación), CHoCH (reversión), Order Blocks, liquidez BSL/SSL,
  premium (caro, shortear) / discount (barato, longuear).

Ver el glosario completo en `AGENT.md`.

---

## Filosofía de trabajo

Medir, no asumir. Toda hipótesis se backtestea antes de creerla. Honestidad sobre
los resultados — un backtest negativo es un éxito: ahorra perder dinero real.
Expectancy sobre win rate. Cuidado con el overfitting y el sesgo de superviviente.
Nada de capital real hasta tener edge positivo con margen, estable en varios
regímenes, y forward testing en papel.

---

## Aviso

Proyecto de uso personal, con fines de análisis y aprendizaje. No es asesoría
financiera. El trading de cripto con apalancamiento conlleva riesgo de pérdida
total del capital. Los resultados de backtest no garantizan resultados futuros.
