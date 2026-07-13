# PumpXia · Módulo de Backtesting (v1)

Backtester walk-forward **sin lookahead** que reconstruye las señales de PumpXia
vela por vela usando la MISMA lógica de producción (`build_audit_row`), simula
cada trade con el `precision_tracker` (parciales, BE, trailing, fees, slippage)
y reporta expectancy en R y curva de equity en dólares sobre tu cuenta real.

## Archivos

```
backtest/
  __init__.py
  history_downloader.py   Descarga Bitunix con caché en disco (JSONL)
  walk_forward.py         Motor sin lookahead + dos modelos de sizing
  metrics.py              Expectancy, drawdown, profit factor, veredicto
  runner.py               Une todo y se conecta con PumpXia real
```

Copiar la carpeta `backtest/` completa dentro de
`D:\Proyectos_2026\Proyectos\PumpXia\`. No pisa nada del proyecto.

## Uso rápido

```powershell
cd D:\Proyectos_2026\Proyectos\PumpXia

# 1. Validar el motor con los majors (rápido, limpio)
python -m backtest.runner --preset majors --interval 1m --account 8000 --risk 1.0

# 2. Muestra por market cap (~15 símbolos)
python -m backtest.runner --preset sample --interval 1m

# 3. Comparar los dos modelos de sizing (ver diferencia de drawdown)
python -m backtest.runner --preset majors --compare-sizing

# 4. Un símbolo puntual con más histórico
python -m backtest.runner --symbols BTCUSDT --interval 1m --max-requests 2000
```

La primera corrida descarga y cachea en `data/backtest_cache/`. Las siguientes
leen de caché (instantáneo). Para forzar re-descarga: `--no-cache`.

## Las dos monedas del reporte

- **R (R-multiple):** el edge puro, independiente del tamaño de cuenta. La
  métrica que decide si el sistema sirve es **expectancy** (R promedio por
  trade). Positiva y estable = sistema viable. El win rate NO es la métrica
  clave: se puede ganar el 40% y ser muy rentable con ganadores grandes.
- **USD sobre $8.000:** curva de equity real, PnL total, y sobre todo el
  **drawdown máximo** — cuánto cayó la cuenta en la peor racha. Ese número
  decide si podés dormir tranquilo, no la ganancia.

## Los dos modelos de sizing

- **RISK_BASED (recomendado, default):** fijás el % de cuenta a arriesgar
  (1-2%) y el tamaño de posición se despeja de la distancia al SL. La pérdida
  al SL es SIEMPRE ese %, sin importar el leverage. Con $8.000 y 1%, un SL
  tocado = exactamente -$80. Verificado en tests.
- **MARGIN_BASED:** replica el sizing actual de PumpXia (margen = cuenta×risk%,
  nocional = margen×leverage). Acá el "1%" NO es la pérdida máxima: con x10 un
  SL al 2% puede costar el 20% del margen de esa posición. Se incluye para que
  veas la diferencia con `--compare-sizing`.

⚠️ **Importante:** el sizing por % de cuenta todavía NO está en PumpXia en vivo
(hoy usa MARGIN_BASED). El backtester lo implementa correctamente para validar
cuánto riesgo por trade sobrevive tu peor racha, ANTES de tocar el motor en
vivo. Ese es el orden seguro.

## Qué NO hace todavía (roadmap)

- **Order book histórico:** en backtest no hay profundidad/spread reales, así
  que esos gates de ejecución se neutralizan (el backtest evalúa la CALIDAD de
  la señal, no la ejecutabilidad en un símbolo ilíquido). En vivo esos gates
  siguen activos. Para las mugres, esto significa que el backtest es optimista
  respecto al slippage real: tenerlo presente.
- **Multi-timeframe combinado:** v1 corre una temporalidad por vez. El paso
  siguiente natural es contexto 15m + gatillo 1m en una sola pasada.
- **Régimen de mercado (BTC bull/bear):** hoy pasa NEUTRAL. Con histórico de
  BTC en paralelo se puede etiquetar cada trade por régimen y ver si el edge
  sobrevive fuera de los bull runs.
- **Sin caché de order book:** los resultados de las mugres hay que leerlos con
  pinza por lo del slippage.

## Interpretación honesta (importante)

El backtester tiene guardarraíles a propósito:
- Con < 30 trades dice "muestra insuficiente, no operar".
- Con expectancy ≤ 0 dice "edge negativo, NO operar".
- Con expectancy positiva pero < 0.1R dice "marginal, frágil".
- Solo con expectancy sólida Y drawdown tolerable sugiere pasar a forward
  testing prolongado.

**Ni el mejor backtest reemplaza al forward testing.** Un backtest excelente es
condición necesaria, no suficiente. El plan sigue siendo: backtest sólido →
forward en papel varias semanas → recién ahí, capital real y de a poco.

## Advertencia sobre overfitting

No elijas los símbolos donde "funcionó mejor" para operar solo esos: con 566
símbolos, algunos van a parecer ganadores por puro azar. Se lee el resultado
AGREGADO del sistema, no los outliers. Backtestear los 566 y quedarse con los
20 mejores es la receta clásica para fundirse creyendo que tenés un sistema.
