# DEVELOPER.md — PumpXia (guía técnica)

Guía práctica para quien programa sobre PumpXia. Complementa a `AGENT.md` (que es
el mapa de alto nivel). Acá van los detalles de implementación: cómo viaja una
señal por el sistema y cómo agregar y testear una hipótesis nueva en el backtester.

---

## 1. Flujo de una señal — del escaneo a Telegram

Recorrido completo de una señal, con los módulos y funciones reales que
intervienen en cada paso.

```
┌─────────────────────────────────────────────────────────────────────┐
│  1. SCAN                                                             │
│  app.py  →  core/symbol_scanner.py                                  │
│  Descubre y prioriza símbolos. Trae velas vía core/bitunix_client.  │
└─────────────────────────────────────────────────────────────────────┘
                              ↓ (por cada símbolo)
┌─────────────────────────────────────────────────────────────────────┐
│  2. ANÁLISIS  ·  app.build_audit_row()                              │
│  Arma un AuditRow (fila auditable) corriendo, en orden:             │
│    a. TechnicalEngine.analyze()    → EMA/RSI/MACD/ADX/VWAP           │
│    b. SMCEngine.analyze()          → HH/HL/LH/LL, BOS, CHoCH, OB,    │
│                                       sweeps, premium/discount        │
│    c. ObjectiveEngine.analyze()    → SL + OBJ1/2/3 (mapea structural_│
│                                       sl → objective_sl para el gate) │
└─────────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────────┐
│  3. CONFIRMACIÓN  ·  core/entry_confirmation_engine.py              │
│  Aplica los gates. Sólo pasa si cumple TODOS:                        │
│    · score ≥ umbral        · alineación SMC ≥ mínimo                 │
│    · calidad SMC ≥ mínimo  · momentum coherente                      │
│    · coherencia de zona (no SHORT en discount / no LONG en premium)  │
│  Resultado → entry_status: "LONG_CONFIRMED" / "SHORT_CONFIRMED" /    │
│              "..._WATCH" / "..._LATE_ENTRY" / "WATCH"                 │
└─────────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────────┐
│  4. TELEGRAM  ·  core/alert_engine.py                              │
│  Sólo se envía si entry_status == "{DIRECTION}_CONFIRMED"            │
│  (gobernado por send_only_confirmed en config).                     │
│  Radar Extreme Reversal (extreme_reversal_engine) es CONTEXTO:      │
│  avisa oportunidades pero NO manda señales de entrada.              │
└─────────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────────┐
│  5. DECISIÓN HUMANA  ·  mesa_validacion.html  (+ botón Telegram)    │
│  Modo LIVE_GUARDED: la persona aprueba/descarta. Si aprueba y opera,│
│  order_builder + autotrade_engine arman y envían la orden.          │
└─────────────────────────────────────────────────────────────────────┘
                              ↓
┌─────────────────────────────────────────────────────────────────────┐
│  6. TRACKING  ·  core/precision_tracker.py                         │
│  Sigue el trade vela a vela: MFE/MAE, toques TP/SL, PnL neto.       │
└─────────────────────────────────────────────────────────────────────┘
```

**Punto clave:** el mismo `build_audit_row()` se usa en vivo Y en el backtest.
Por eso el backtest mide exactamente lo que opera producción, sin divergencias.

---

## 2. Cómo agregar una hipótesis nueva al backtester

El backtester está diseñado para probar hipótesis rápido y sin lookahead. El
contrato es simple: una **`signal_fn`** que, dada una ventana de velas, devuelve
una señal o `None`.

### 2.1 El contrato de `signal_fn`

```python
def signal_fn(window: List[Candle], symbol: str) -> Optional[dict]:
    """
    window: velas HASTA el momento de evaluación (nunca el futuro).
            El último elemento window[-1] es la vela actual.
    symbol: el símbolo que se está evaluando.

    Devuelve None si no hay señal, o un dict con:
    """
    return {
        "confirmed": True,
        "direction": "LONG",           # o "SHORT"
        "entry": float,                # precio de entrada
        "tp1": float, "tp2": float, "tp3": float,   # objetivos
        "sl": float,                   # stop loss
        "tp_close_percents": [40.0, 70.0, 100.0],   # % acumulado de cierre por TP
        "grade": "MI_HIPOTESIS",       # etiqueta libre
        "entry_score": float,          # score/fuerza (libre)
        "smc_setup": "MI_SETUP",       # etiqueta libre
    }
```

**Regla de oro — SIN LOOKAHEAD:** `signal_fn` sólo puede mirar `window`, que
termina en la vela actual. Nunca acceder a velas futuras. El motor
(`walk_forward.py`) ya garantiza pasar sólo `candles[:i+1]`; no romper eso.

### 2.2 Pasos concretos

1. **Crear el detector** en `backtest/` (ej. `backtest/mi_hipotesis.py`) con una
   función que arme la `signal_fn`. Mirar `accumulation_detector.py` como
   plantilla completa (detector + `make_*_signal_fn`).

2. **Definir SL y TP con criterio.** El SL debería respetar la volatilidad
   (usar ATR, no un % arbitrario) y el TP1 ofrecer un ratio sano (≥1.5R). Ver
   cómo lo hace `make_accumulation_signal_fn`.

3. **Crear un runner** (ej. `backtest/mi_hipotesis_runner.py`) o reusar
   `runner.py`. El runner:
   - baja/cachea velas con `HistoryDownloader`,
   - crea un `BacktestConfig` (cuenta, riesgo, sizing, exit_mode, slippage),
   - instancia `WalkForwardBacktester(cfg, signal_fn)`,
   - corre `bt.run_symbol(symbol, candles)` por cada símbolo,
   - junta los trades y llama `compute_report()` + `format_report()`.

4. **Elegir slippage realista.** Majors: 0.03%. Mugres: 0.15% (`--mugre-slippage`
   o `slippage_pct=0.15`). En símbolos ilíquidos el slippage real puede ser peor
   aún; leer resultados ajustados con cautela.

### 2.3 Ejemplo mínimo

```python
# backtest/mi_hipotesis.py
from typing import List, Optional
from core.models import Candle

def make_signal_fn():
    def signal_fn(window: List[Candle], symbol: str) -> Optional[dict]:
        if len(window) < 50:
            return None
        c = window[-1]
        # ejemplo tonto: entrar LONG si la vela cerró > 2% sobre su apertura
        if (c.close - c.open) / c.open > 0.02:
            entry = c.close
            sl = entry * 0.98            # SL 2%
            return {
                "confirmed": True, "direction": "LONG", "entry": entry,
                "tp1": entry * 1.03, "tp2": entry * 1.06, "tp3": entry * 1.09,
                "sl": sl, "tp_close_percents": [40.0, 70.0, 100.0],
                "grade": "DEMO", "entry_score": 1, "smc_setup": "DEMO",
            }
        return None
    return signal_fn
```

```python
# correrlo
from backtest.history_downloader import HistoryDownloader
from backtest.walk_forward import BacktestConfig, WalkForwardBacktester
from backtest.metrics import compute_report, format_report
from backtest.mi_hipotesis import make_signal_fn

dl = HistoryDownloader()
cfg = BacktestConfig(account_usd=8000, risk_pct=1.0, exit_mode="BE_PLUS_TRAIL",
                     slippage_pct=0.15)
bt = WalkForwardBacktester(cfg, make_signal_fn())

trades = []
for sym in ["1000PEPEUSDT", "WIFUSDT", "POPCATUSDT"]:
    candles = dl.download(sym, "5m", max_requests=200)
    trades += bt.run_symbol(sym, candles)

print(format_report(compute_report(trades, 8000), "Mi hipótesis · mugres 5m"))
```

### 2.4 Cómo leer el resultado (checklist honesto)

- **Expectancy > 0 con margen** (ej ≥ +0.15R tras slippage) → hay algo. Seguir.
- **Expectancy ~0 o positiva por poco** → el slippage real se la come. No sirve.
- **Expectancy < 0** → hipótesis falsada. Registrarla en `AGENT.md` (sección 6)
  y no re-proponerla sin datos nuevos.
- **Mirar SIEMPRE el drawdown** además de la expectancy. Un sistema positivo con
  DD del 80% es inoperable en la práctica.
- **Validar en varios regímenes** (BULL/BEAR/RANGE) — usar histórico largo
  (5m tiene ~208 días, 15m ~625). No concluir sobre 10 días de un solo régimen.
- **Verificar el nº de señales.** Muy pocas (<30) = sin significancia estadística.

---

## 3. Config del backtest (`BacktestConfig`) — parámetros útiles

| Parámetro | Qué hace |
|-----------|----------|
| `account_usd`, `risk_pct` | Cuenta y % arriesgado por trade. |
| `sizing_model` | `RISK_BASED` (recomendado) o `MARGIN_BASED`. |
| `exit_mode` | STATIC / BE_AFTER_TP1 / BE_AT_1PCT / TRAIL_ATR / BE_PLUS_TRAIL / SCALP_R. |
| `tp_close_percents` | % acumulado de cierre por TP, ej `(40, 70, 100)`. |
| `slippage_pct` | 0.03 majors, 0.15 mugres. |
| `max_hold_candles` | Velas máx antes de expirar el trade. |
| `trail_atr_mult`, `trail_activate_r` | Ancho del trailing y cuándo se activa. |
| `scalp_target_r`, `scalp_be_at_r` | Para exit_mode SCALP_R. |

Modos de comparación ya listos en `runner.py`:
`--compare-exits` (reglas de salida), `--compare-partials` (repartos de cierre),
`--compare-scalp` (targets de scalp), `--diag` (embudo de por qué no confirma).

---

## 4. Reglas de higiene al modificar el código

- Tras editar un `.py`, **reiniciar** el proceso (scanner/dashboard). Python no
  recarga en caliente.
- Guardar backups antes de cambios grandes (patrón `*_pre_vXX_backup.py`).
- Cualquier cambio en gates o objetivos: **correr el backtest antes y después**
  para ver el efecto en expectancy. No cambiar a ciegas.
- Al tocar la lógica de SL/TP, verificar que la secuencia de objetivos siga
  siendo estrictamente creciente en distancia (hubo un bug de esto; ver AGENT.md).
- Registrar toda hipótesis probada en la tabla de `AGENT.md` sección 6.
```
