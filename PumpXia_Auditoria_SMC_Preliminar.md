# PumpXia — Auditoría SMC preliminar

Fuente: `Reporte 02-07-2026 para mejora SMC.zip`

## Material recibido

- `technical_trades_events.csv`
- 13 archivos diarios de `scan_audit` entre 2026-06-17 y 2026-07-02
- `history.csv` y `latest.json` del radar Extreme Reversal
- `autotrade_orders.csv`
- `config.yaml`
- `app.py`
- `smc_engine.py`
- `entry_confirmation_engine.py`
- `extreme_reversal_engine.py`
- `autotrade_engine.py`

## Volumen de datos

- 628 eventos de seguimiento
- 127 operaciones/trade_id seguidas
- 119 eventos `ALERT_SENT`
- 347 filas de auditoría con entrada confirmada

## Resultados terminales observados

- 36 cierres por TP
- 12 cierres por SL
- 44 expiradas sin toque
- 18 ambiguas TP/SL dentro del mismo período diario
- 8 cierres por trailing estructural
- 2 invalidaciones estructurales terminales todavía abiertas en la muestra

Estos conteos no equivalen todavía a rentabilidad neta: faltan ponderar cierres parciales, BE, trailing, comisiones y secuencia intrabar.

## Hallazgos prioritarios

### 1. Asimetría fuerte SHORT vs LONG

En casos limpios TP/SL:

- SHORT: 31 TP / 6 SL
- LONG: 5 TP / 6 SL

La lógica LONG necesita filtros más estrictos o un motor separado. No conviene mantener parámetros espejo.

### 2. El SMC actual discrimina muy poco

En los 48 resultados limpios TP/SL:

- `smc_sweep`: NONE en 48/48
- `smc_zone`: MID en 47/48
- `smc_choch`: NONE en 47/48
- `structure_label`: RANGO en 35/48

Esto indica que el motor actual etiqueta SMC, pero rara vez detecta eventos estructurales realmente discriminantes.

### 3. Score saturado

`entry_score` tiene mediana 80 tanto en TP como en SL, NO_HIT y AMBIG. La confianza también se concentra cerca de 93–95.

El score actual no ordena bien la calidad de las señales. Debe pasar a ser variable, con penalizaciones reales y confluencias ponderadas.

### 4. Demasiados casos no evaluables

- 44 `EXPIRED_NO_HIT`
- 18 `AMBIGUOUS_TP_SL_DAY`

El tracking diario no permite conocer el orden intrabar cuando TP y SL aparecen dentro de la misma vela/período. Para calibración SMC debe usarse tracking de menor temporalidad o descargar velas posteriores desde la entrada.

### 5. Objetivos dinámicos

En resultados limpios:

- 0 objetivos: 0 TP / 2 SL
- 1 objetivo: 17 TP / 7 SL
- 2 objetivos: 10 TP / 1 SL
- 3 objetivos: 8 TP / 1 SL

No debe registrarse una entrada operable sin al menos un objetivo válido y un SL válido. La presencia de 2–3 niveles estructurales parece asociarse a mejores resultados, aunque la muestra aún es pequeña y sesgada.

### 6. Volumen y ADX no bastan

Las pérdidas tuvieron medianas incluso mayores de ADX y ratio de volumen que las ganadoras. Por sí solos, “fuerza” y “volumen alto” también confirman impulsos tardíos.

Se debe distinguir:

- volumen de continuación;
- volumen de clímax/agotamiento;
- absorción;
- desplazamiento con cierre;
- volumen posterior a sweep.

## Cambios recomendados para el siguiente motor

1. Separar completamente parámetros LONG y SHORT.
2. Detectar swings confirmados con tolerancia ATR y separación mínima, no sólo fractales `lr=2`.
3. BOS por cierre de vela, no únicamente por precio actual atravesando el último swing.
4. CHoCH condicionado a una tendencia previa válida y ruptura del swing protegido.
5. Sweeps por penetración + cierre de retorno + tolerancia ATR.
6. FVG persistente con zona, mitigación, temporalidad y estado; no sólo comparar las últimas 3 velas.
7. Premium/discount calculado sobre dealing range estructural, no sobre máximo/mínimo genérico de 120 velas.
8. Score no saturado, con contribuciones y penalizaciones guardadas por separado.
9. Tracking posterior en 1m/5m para resolver secuencia TP/SL y MFE/MAE.
10. Métricas de PnL ponderadas por cierre parcial, BE, trail, fees y slippage.
