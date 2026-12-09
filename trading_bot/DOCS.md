# Trading Bot

Analiza **todos los pares spot en EUR de OKX** al cerrar cada vela intradía (15m, 30m o 1H)
y sugiere los que cumplen todas las reglas activas. Si estás de acuerdo con una sugerencia,
indicas el importe, revisas la orden y la confirmas: la app compra a mercado y pone en OKX
una orden **OCO** con el take profit y el stop loss, que protege la posición aunque Home
Assistant esté apagado.

> No es asesoramiento financiero. Estas reglas no están validadas con datos históricos:
> úsalas primero en **Demo trading**.

## Reglas por defecto

Se evalúan sobre la **última vela cerrada**:

| Regla | Por defecto |
|---|---|
| Precio de cierre por encima de la EMA | EMA 100 |
| RSI ≥ mínimo y subiendo frente a la vela anterior | RSI 14 ≥ 60 |
| Estocástico %K por encima del nivel y por encima de %D | %K 14, suavizado %K 1, %D 3; %K > 65 |
| MACD por encima de su señal | 12, 26, señal 9 |
| Volumen de 24 h en EUR | ≥ 10.000 € |
| Take profit / stop loss desde el precio real de compra | +5 % / −2,5 % |

Todo se cambia en la pestaña **Parámetros** del panel (se guarda en `/data/bot_params.json`).
Cada regla se puede desactivar.

## Comprar

1. En **Señales**, escribe el importe en EUR y pulsa **Revisar**.
2. La página de confirmación muestra la cuenta (DEMO o DINERO REAL), el precio sugerido, el
   actual, el TP, el SL y la pérdida máxima aproximada.
3. **Confirmar compra** (válido 5 minutos y una sola vez). No se compra si:
   - el importe supera el máximo por orden,
   - no hay saldo suficiente en EUR,
   - el precio se ha movido más del desvío máximo desde la sugerencia.

Las órdenes no se reintentan nunca: un reintento tras un corte podría comprar dos veces.

## Claves de OKX

- Crea las claves en **Demo trading** mientras `okx_demo` esté activado.
- Permisos **Read + Trade**. Nunca Withdraw.
- Vincúlalas a la IP pública de Home Assistant.

Sin claves, el panel funciona igual pero solo muestra señales.

## Operaciones

La pestaña **Operaciones** lista las posiciones abiertas desde el bot y el estado de su OCO
en OKX (`live`, `effective` cuando saltó el TP o el SL, `canceled`). Pulsa **Actualizar
estado desde OKX** para releerlo.
