# AGENT.md — PumpXia - Creador Kevin Windecker - Discord @itsgranjk


||||||  ||    || ||||   ||| ||||||     |||   ||| ||  ||||||
||  ||| ||    || || |||| || ||   ||      || ||   || ||    ||    |||      
||||||  ||    || ||  ||  || ||||||        |||    || ||||||||  |||||||
||      ||    || ||      || ||           || ||   || ||    ||    |||    
||      |||||||| ||      || ||         |||   ||| || ||    ||



Guía de contexto del proyecto para desarrolladores y agentes de IA que trabajen
sobre este repositorio. Resume qué es PumpXia, cómo está construido, qué se
validó con datos y qué se aprendió. Leer esto antes de proponer cambios.

---

## 1. Qué es PumpXia

PumpXia es un **sistema personal de análisis de trading de cripto** (futuros
USDT perpetuos en Bitunix). Escanea ~567 símbolos, aplica análisis Smart Money
Concepts (SMC), y genera señales auditables con entrada, objetivos y stop.

**Es una herramienta de análisis y decisión, NO un bot que imprime plata.** Esta
distinción es central y está respaldada por los backtests (ver sección 6). El
sistema propone; el criterio humano valida y decide.

Uso previsto actual: **semi-discrecional**. El scanner filtra el ruido de cientos
de símbolos y arma la tesis técnica; una persona valida cada señal (mirando BTC,
TradingView, contexto) antes de decidir operar. La hipótesis abierta y en
medición es si ese filtro humano agrega valor estadístico real.

- Proyecto local del usuario: `D:\Proyectos_2026\Proyectos\PumpXia\`
- Modo de ejecución: `LIVE_GUARDED` (señal → aprobación humana en Telegram → orden).
- Idioma del proyecto y la comunicación: español.
- NO se comparte ni comercializa. Es de uso personal.

---

## 2. Arquitectura (módulos principales)

### Entrada / escaneo
- `app.py` — Orquestador. Escanea símbolos, arma cada `AuditRow` (fila auditable
  con toda la lectura), corre los engines y decide qué señales confirman.
  `build_audit_row()` es la función central.
- `core/symbol_scanner.py` — Descubre y prioriza los símbolos a escanear.
- `core/bitunix_client.py` — Cliente de la API de Bitunix (velas, tickers, depth).
- `core/pump_detector.py` — Detección base de pump/dump por símbolo.

### Análisis
- `core/smc_engine.py` — **Motor SMC (v10).** Calcula swings (HH/HL/LH/LL por
  cuerpos), BOS, CHoCH, Order Blocks, EQH/EQL, sweeps de liquidez (por mechas),
  displacement, y premium/discount (las "fases" del mercado). ATR% normaliza los
  buffers. Es el corazón del análisis estructural.
- `core/technical_engine.py` — Indicadores clásicos (EMA, RSI, MACD, ADX, VWAP).
- `core/entry_confirmation_engine.py` — **Gate de confirmación.** Decide si una
  señal pasa a confirmada. Aplica umbrales de score, alineación SMC, calidad,
  momentum, y coherencia de zona (no shortear en discount, no longuear en premium).
- `core/extreme_reversal_engine.py` — Radar de reversión extrema. Detecta
  agotamiento de ganadoras (posible SHORT) y capitulación de perdedoras (posible
  LONG). **Es contexto, NO abre operaciones.**
- `core/precision_tracker.py` — Simula el recorrido real de un trade vela a vela
  (MFE/MAE en % y R, secuencia de toques TP/SL, PnL neto con fees y slippage).

### Objetivos y ejecución
- `trade/objective_engine.py` — **Calcula SL y objetivos (TP1/TP2/TP3).** SL por
  pivots + piso de ATR (o SL fijo % si `fixed_sl_enabled`). Objetivos por niveles
  estructurales con ratio mínimo (TP1 ≥ 1.5R) y secuencia creciente garantizada.
- `trade/structure_exit_engine.py` — Gestión de salida (BE, trailing).
- `trade/risk_guard.py` — Guardas de riesgo.
- `trade/order_builder.py` / `autotrade_engine.py` — Construcción y envío de órdenes.
- `core/alert_engine.py` — Alertas a Telegram.

### Interfaz
- `dashboard.py` — Dashboard Streamlit (tablas, rankings, tracking TP/SL, modal
  de alertas con horario ARG).
- `mesa_validacion.html` — **Panel semi-discrecional independiente** (HTML suelto,
  no Streamlit). Carga señales, permite aprobar/descartar con criterio, registra
  resultados y mide si el ojo humano mejora la expectancy vs el sistema solo.

### Backtesting (`backtest/`)
- `history_downloader.py` — Descarga y cachea velas históricas de Bitunix.
- `walk_forward.py` — **Motor de backtest SIN LOOKAHEAD.** En la vela `i` sólo usa
  `candles[:i+1]`. Sizing RISK_BASED (recomendado) o MARGIN_BASED. Gestión de
  salida configurable (STATIC, BE_AFTER_TP1, BE_AT_1PCT, TRAIL_ATR, BE_PLUS_TRAIL,
  SCALP_R). Etiqueta régimen de mercado (BULL/BEAR/RANGE).
- `metrics.py` — Expectancy (métrica clave), drawdown, profit factor, desglose por
  dirección/grado/régimen. Veredicto honesto.
- `runner.py` — CLI. Modos: `--compare-exits`, `--compare-partials`,
  `--compare-scalp`, `--diag`. Presets: `majors`, `sample`, `mugres`.
- `accumulation_detector.py` / `accumulation_runner.py` — Detector de acumulación
  por volumen (hipótesis testeada, ver sección 6).

---

## 3. Cómo correr

```powershell
# Scanner en vivo (manda señales a Telegram):
python app.py

# Dashboard:
streamlit run dashboard.py

# Mesa de validación: abrir mesa_validacion.html en el navegador (doble clic).

# Backtest:
python -m backtest.runner --preset majors --interval 5m --compare-exits
```

Tras reemplazar cualquier `.py`, **reiniciar el proceso** (Python carga en memoria;
el código nuevo no aplica hasta reiniciar). El backtest sí lee el disco fresco
cada corrida.

---

## 4. Conceptos de trading que maneja el sistema

- **SMC** — Smart Money Concepts: leer el mercado como lo harían los grandes.
- **CHoCH** (Change of Character) — primer aviso de posible reversión.
- **BOS** (Break of Structure) — confirmación de continuación de tendencia.
- **HH/HL/LH/LL** — estructura de máximos/mínimos (fuerza compradora/vendedora).
- **Premium / Discount** — zona cara (arriba) / barata (abajo). Regla: shortear
  desde premium, longuear desde discount.
- **Liquidez BSL/SSL** — zonas donde se acumulan stops; los grandes las cazan.
- **Order Block / POI** — zona donde es probable que el precio reaccione.
- **R-multiple** — 1R = distancia entrada→SL. Todo se mide en múltiplos de R.
- **Expectancy** — `(win% × R_ganado) − (loss% × R_perdido)`. **Es la única
  métrica que decide si un sistema gana. El win rate NO alcanza.**

---

## 5. Principios de trabajo sobre este proyecto (IMPORTANTE)

Estos principios se ganaron con la experiencia del proyecto. Respetarlos:

1. **Medir, no asumir.** Toda hipótesis de trading se backtestea antes de creerla.
   Los datos mandan sobre la intuición y sobre lo que "parece" en un gráfico.
2. **Honestidad brutal sobre resultados.** No endulzar. Un backtest negativo es un
   éxito: ahorra perder dinero real. El objetivo es la verdad, no la esperanza.
3. **Cuidado con el overfitting.** No optimizar infinitamente sobre pocos días o
   pocos símbolos. Validar en varios regímenes de mercado.
4. **Sin lookahead.** El backtest jamás puede ver el futuro. Verificar siempre.
5. **Expectancy, no win rate.** Un 70% de aciertos con ganadores chicos y
   perdedores grandes pierde plata. Ganar 1 buen R vale más que evitar 100 chicos.
6. **Sesgo de superviviente.** Un pump que explotó se ve obvio *después*. La
   pregunta siempre es: ¿era detectable ANTES, en tiempo real, sin saber el final?
7. **Nada de capital real** hasta tener edge positivo con margen sobre slippage,
   estable en varios regímenes, y forward testing en papel.

---

## 6. Registro de hipótesis probadas (qué dijeron los datos)

Historial honesto de lo que se testeó. **No re-proponer lo ya falsado sin datos
nuevos.** "FALSADO" acá significa *sin edge operado de forma 100% mecánica* — NO
significa que la señal sea inútil como insumo para la decisión humana. La
diferencia es central: el sistema no gana solo, pero es el motor de análisis sobre
el que el criterio humano puede (hipótesis en medición) construir una ventaja.

| Hipótesis | Resultado | Veredicto |
|-----------|-----------|-----------|
| SMC mecánico (operar señales SMC **a ciegas**, sin humano) | Expectancy ~-0.9R en 208 días. Los grados A+ pierden igual que los B. | **FALSADO como sistema automático.** Leer estructura ≠ tener edge por sí solo. La señal sigue sirviendo como insumo para la decisión humana. |
| Gestión de salida (BE, trailing) | Mejoró de -0.9R a -0.16R. No alcanzó a positivo. | Mejora real pero insuficiente sola. |
| Rebalanceo LONG/SHORT | Corrigió sesgo (gate LONG pedía 3 timeframes vs 2). | Correcto, pero no da edge por sí solo. |
| Objetivos sanos (SL por ATR, TP1≥1.5R) | Corrigió ratio invertido (0.68→1.5). | Correcto estructuralmente. |
| Scalp rápido (salir a R fijo chico) | Sube win rate pero expectancy sigue negativa. | **FALSADO.** Ganadores muy chicos. |
| Acumulación por volumen (vol↑ + precio quieto → pump) | 13.266 casos: 22% explota, expectancy -0.08R. Con "dejar correr": -0.17R, mejor trade solo +10R. El +500% de EVAA no apareció ni una vez. | **FALSADO.** El volumen precede al precio (94%) pero no distingue pump real de ruido. Sesgo de superviviente. |
| **Validación humana (mesa)** | En medición. Requiere 30-40 decisiones registradas (aprobadas Y descartadas). | **ABIERTA.** La carta más realista. |

**Conclusión general:** con sólo precio + volumen (lo que da la API de Bitunix),
no se encontró edge mecánico. Los sistemas que ganan cazando pumps usan datos que
este proyecto no tiene (order flow en tiempo real, on-chain de ballenas, funding/
open interest). La avenida no falsada es (a) el criterio humano sobre las señales,
y (b) potencialmente incorporar datos nuevos (OI, funding) — sin garantía.

---

## 7. Bugs históricos corregidos (no reintroducir)

- **SL no llegaba al gate:** `ObjectiveEngine` exponía `structural_sl` pero el gate
  leía `objective_sl`. Se mapean en `build_audit_row`. Afectaba producción.
- **Gate LONG desbalanceado:** pedía momentum en 3 timeframes vs 2 del SHORT.
  Emparejado.
- **SHORT en discount permitido por CHoCH:** un CHoCH bajista en discount es
  trampa, no reversión válida. Ahora la zona manda.
- **Objetivos desordenados:** al empujar TP1 a 1.5R, OBJ2/OBJ3 quedaban detrás.
  Ahora se descartan y reconstruyen escalonados con guardarraíl de orden creciente.
- **R inflado con BE:** al mover SL a break-even, el R se calculaba contra el SL
  movido (inflaba a +27R). Ahora R se mide siempre contra el riesgo INICIAL.

---

## 8. Estado actual y próximo paso

- **Prueba activa:** SL fijo (`fixed_sl_enabled: true`, 2% normal / 4% mugre).
  Reversible poniendo `fixed_sl_enabled: false` (vuelve al SL estructural por ATR).
  Nota: con SL fijo 2% y ATR ~0.5% en 1m, los objetivos se arman por múltiplos de
  R (los pivots estructurales quedan demasiado cerca). Es consecuencia esperada.
- **Foco actual:** juntar datos en la `mesa_validacion.html` — registrar 30-40
  decisiones (aprobadas y descartadas) con sus resultados reales, para medir si el
  criterio humano mejora la expectancy vs el sistema completo.
- **Backups:** los `*_pre_v10_backup.py` son puntos de guardado previos. No borrar.

---

*Última actualización del contexto: proyecto en fase de validación semi-discrecional.
El sistema es una herramienta de análisis auditable; su valor está en informar la
decisión humana, no en operar solo. Mantener siempre el rigor de medir antes de
creer, y la honestidad sobre los resultados.*
