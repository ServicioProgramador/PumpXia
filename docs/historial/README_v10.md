# PumpXia v10 — SMC Pro + Precision Tracker

Upgrade sobre el v9, compatible hacia atrás. Cubre los 10 puntos de la
auditoría preliminar, incluidos los dos que faltaban (tracking de secuencia
TP/SL y PnL neto ponderado).

## Archivos incluidos

| Archivo | Estado | Qué cambia |
|---|---|---|
| `core/smc_engine.py` | REEMPLAZA | Motor SMC v10 completo |
| `core/precision_tracker.py` | NUEVO | MFE/MAE, secuencia TP/SL, PnL neto |
| `core/scan_audit.py` | REEMPLAZA | +17 columnas SMC v10 en AuditRow |
| `app.py` | REEMPLAZA | Integración tracker + señal Telegram v10 |
| `dashboard.py` | REEMPLAZA | Analista con niveles validados + OB/EQ/ATR |
| `config.yaml` | REEMPLAZA | Params v10 + LONG más exigente |

## Instalación (Windows)

```powershell
cd D:\Proyectos_2026\Proyectos\PumpXia_v1_4
# 1. Backup manual de seguridad (recomendado)
Copy-Item app.py app_pre_v10.py
Copy-Item dashboard.py dashboard_pre_v10.py
Copy-Item config.yaml config_pre_v10.yaml
Copy-Item core\smc_engine.py core\smc_engine_v9.py
Copy-Item core\scan_audit.py core\scan_audit_v9.py
# 2. Copiar los archivos del zip respetando las rutas
# 3. Verificar
python -c "import app; print('OK v10')"
python app.py --once
```

No hay dependencias nuevas: usa exactamente el mismo `requirements.txt`.

## Migraciones automáticas (no requieren acción)

- `data/scan_audit/AAAA-MM-DD_scan.csv`: al primer scan v10 el archivo del día
  se respalda como `*_pre_v9_<timestamp>.csv` y se recrea con las 17 columnas
  nuevas (mismo mecanismo que ya usó el v9).
- `data/technical_trades_events.csv`: se respalda como `.bak_v10` y se migra
  el header agregando `mfe_pct, mae_pct, mfe_r, mae_r, first_touch_event,
  pnl_pct, pnl_r` sin perder filas.

## Qué cambia en el motor SMC (v10)

1. **Tolerancias por ATR.** Buffers de ruptura y penetración de sweep ahora son
   `max(config %, mult × ATR%)`. Un símbolo volátil no dispara BOS falsos y uno
   lento no exige rupturas imposibles. Nuevo campo `smc_atr_pct`.
2. **Sweep multi-vela.** Se busca en las últimas `sweep_lookback_candles` (8) y
   se reporta `smc_sweep_age` y `smc_sweep_reclaimed`. Además cada vela se
   compara contra el pivot confirmado ANTERIOR a ella: la mecha del propio
   sweep se confirmaba como pivot 3 velas después y se "auto-borraba".
3. **Estructura por cuerpos, liquidez por mechas.** La tendencia HH/HL vs LH/LL
   se clasifica con pivots de cuerpo (una mecha de sweep no es un higher-high
   real); niveles, sweeps y EQH/EQL siguen midiendo mechas, que es donde viven
   los stops.
4. **Order Blocks.** Última vela contraria antes de un desplazamiento de cuerpo
   ≥ 1.6×ATR. Campos: dirección, zona low/high, estado OPEN/PARTIAL/MITIGATED,
   distancia y edad. Suma a quality y alignment (más si el precio está dentro
   del OB de la dirección del trade).
5. **Displacement.** `smc_displacement` y `smc_displacement_strength` (en
   múltiplos de ATR).
6. **EQH/EQL.** Dobles techos/pisos casi iguales (tolerancia ATR) = pools de
   liquidez. Un SHORT tras barrer un EQH suma; un LONG con EQH intacto encima
   recibe riesgo ("imán de liquidez").
7. **Niveles operables validados.** `smc_invalidation_level` y
   `smc_trigger_level` SIEMPRE del lado correcto del precio. Verificado sobre
   792 filas reales del scan: 0 niveles del lado equivocado (el v9 podía citar
   una invalidación SHORT ya recuperada tras un rally).

## Precision Tracker (puntos 9 y 10 de la auditoría)

- **Secuencia real de toques.** `_evaluate_open_trades_for_symbol` ahora camina
  las velas 1m nuevas en orden y registra qué se tocó primero. El cierre diario
  usa esa secuencia: `AMBIGUOUS_TP_SL_DAY` sólo sobrevive para trades legacy o
  el caso extremo de TP y SL dentro de la MISMA vela 1m (y ahí aplica la
  política `intra_candle_policy: WORST_CASE` = SL primero, flaggeado).
- **Estados nuevos de cierre:** `CLOSED_TPn_THEN_SL` (tomó parciales y después
  barrió el stop) además de los existentes.
- **MFE/MAE.** Cada trade acumula `mfe_pct/mae_pct` y `mfe_r/mae_r` (contra la
  distancia entry→SL). Es la métrica que permite recalibrar objetivos y stops.
- **PnL neto estimado.** Pondera parciales según `tp_close_percents`
  (acumulativos), BE y trailing, con fees taker 0.06%/pierna y slippage 0.03%
  (configurables en `alerts`). Si el SL fue primero, ningún TP posterior
  cuenta. El resultado se agrega a la nota del cierre diario y al CSV.

## Config

- `smc_engine`: nuevos `atr_period, break_buffer_atr_mult,
  sweep_penetration_atr_mult, sweep_lookback_candles, sweep_max_age,
  ob_lookback, ob_displacement_atr_mult, ob_max_distance_pct,
  eq_tolerance_atr_mult`.
- `alerts`: `intra_candle_policy, pnl_taker_fee_pct, pnl_slippage_pct`.
- `entry_confirmation.profiles.balanced.long`: endurecido
  (`min_volume_ratio_5m 2.5, max_rsi 70, min_entry_score 80`) por la asimetría
  de la auditoría (SHORT 31TP/6SL vs LONG 5TP/6SL). Revertir cuando los datos
  forward con MFE/MAE demuestren lo contrario.

## Dashboard y Telegram

- Analista: escenario principal/invalidación con niveles validados por lado del
  precio (si no hay nivel válido dice N/D, nunca un nivel absurdo), y el bloque
  "Desequilibrio y liquidez" suma Order Block, EQH/EQL y ATR.
- Señal Telegram v10: sweep con edad y recuperación, línea de OB y de liquidez
  EQ cuando existen, condición operativa con niveles validados.

## Plan de calibración recomendado

1. Correr v10 en modo normal 2-3 semanas (los scans nuevos ya guardan las 17
   columnas SMC y los trades acumulan MFE/MAE + secuencia).
2. Re-auditar con la misma metodología: ahora con secuencia real y PnL neto,
   los 18 ambiguos y la incógnita de "¿cuánto recorrió antes del SL?"
   desaparecen.
3. Recién ahí ajustar pesos de quality/alignment y los gates LONG con
   evidencia forward, no con la muestra vieja.

⚠️ Todo el sistema sigue siendo tracking/paper-audit de señales: no abre
órdenes reales y nada de esto constituye asesoría financiera. Antes de
conectar capital real, backtesting riguroso y forward testing prolongado son
innegociables.
