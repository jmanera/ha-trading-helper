# ADR 0006: Trading Bot con reglas intradía sobre pares EUR

Fecha: 2026-12-09 · Estado: propuesta

## Contexto

Se pide un MVP que analice todos los pares de OKX en EUR en velas intradía (15m a 1H) con
reglas fijas (precio > EMA 100, RSI 14 ≥ 60 subiendo, estocástico 14/1/3 con %K > 65 y
%K > %D, MACD 12/26 por encima de la señal, volumen > 10.000), sugiera una entrada y, si el
usuario está de acuerdo, abra la posición con un importe dado y TP/SL por defecto de +5 % y
−2,5 %. Los parámetros deben poder cambiarse desde el panel.

## Decisiones

1. **Sexta app, `trading_bot`**, con el código en `src/ha_trading_helper/bot/`: panel por
   ingress, como la Bitácora y los Fundamentales. Sin MQTT ni base de datos: dos ficheros
   JSON en `/data` (`bot_params.json`, `bot_trades.json`).
2. **Dominio `eea.okx.com` por defecto**: es donde están los pares en EUR y las cuentas de
   España. Datos de mercado y órdenes van al mismo dominio.
3. **Reglas sobre la última vela cerrada**, nunca la que está en curso. Un análisis al cerrar
   cada vela (más 20 s) y otro a demanda. Una sola petición de 300 velas por par.
4. **«Volumen > 10K» = volumen de 24 h en EUR** del ticker (`volCcy24h`). Se aplica antes de
   descargar velas, así que un análisis solo lee las velas de los pares líquidos.
5. **RSI «en tendencia alcista» = RSI actual ≥ mínimo y mayor que el de la vela anterior.**
   El estocástico usa %K bruto suavizado con SMA y %D = SMA de %K (como TradingView).
6. **Precio de entrada sugerido = último precio al analizar.** La compra es a mercado: una
   orden límite exigiría vigilar el fill para poner el TP/SL después. Antes de comprar se
   compara con el precio actual y se rechaza si se ha movido más del desvío máximo (1 %).
7. **TP/SL como una orden OCO en OKX**, calculada sobre el precio real de compra y por la
   cantidad neta de comisión redondeada al lote. Protege aunque HA esté apagado. Si OKX la
   rechaza, la compra queda registrada con un aviso para ponerla a mano.
8. **Confirmación en dos pasos** con token de un solo uso que caduca a los 5 minutos;
   importe máximo por orden; órdenes sin reintentos (ADR 0002); demo activado por defecto.

9. **Importe = saldo disponible en EUR** de OKX (`availBal`), leído al abrir Señales (caché de
   30 s). Por defecto es el 100 % y sin máximo por orden; ambos son configurables.
10. **Operaciones muestra la cuenta entera**: saldos de `/account/balance` valorados con su par
    EUR, TP/SL de `/trade/orders-algo-pending` (`conditional,oco`) y la entrada del bot cuando
    la compra es suya y su OCO no ha saltado.

## Consecuencias

- Las reglas no están validadas con datos históricos. En un mercado alcista generalizado
  sugieren muchos pares a la vez y muy correlacionados.
- El bot no limita cuántas posiciones abres. Con el 100 % por defecto, una compra usa todo el
  saldo en EUR.
- Siguiente paso natural: un backtest de estas reglas con el motor de `backtest/`.

## Actualización: backtest y temporalidad superior (2026-12-10)

- `ha-trading-helper bot backtest` evalúa las mismas reglas vectorizadas sobre el historial
  de OKX (señal al cierre, compra en la apertura siguiente, SL antes que TP dentro de la vela,
  comisión y deslizamiento por lado) y separa los resultados por régimen de ADX 14.
- Con un año de velas de 15m (57 pares) las reglas tienen expectativa negativa en todas las
  variantes. Un TP/SL simétrico de 2 % da un 49 % de aciertos, es decir, sin ventaja. Los
  filtros de temporalidad superior (par y BTC sobre su EMA en 4H o 1D, construidos solo con
  velas ya cerradas) reducen las pérdidas operando menos; no se activan por defecto.
- Las stablecoins se excluyen del universo: frente al EUR no alcanzan el TP y bloquean el
  saldo.
