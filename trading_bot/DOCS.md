# Trading Bot

Analiza **todos los pares spot en EUR de OKX** (salvo las stablecoins, como USDT o USDC, que
apenas se mueven frente al euro) al cerrar cada vela intradía (15m, 30m o 1H) y sugiere los que cumplen todas las reglas activas. Si estás de acuerdo con una sugerencia,
indicas el importe, revisas la orden y la confirmas: la app compra a mercado y pone en OKX
una orden **OCO** con el take profit y el stop loss, que protege la posición aunque Home
Assistant esté apagado.

> No es asesoramiento financiero. En el backtest de un año (dic 2025 – dic 2026, un año
> bajista) estas reglas **perdieron dinero** con todas las variantes probadas: úsalas
> primero en **Demo trading**.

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
| Importe de cada compra | 100 % del saldo disponible en EUR, sin máximo por orden |
| Máximo de posiciones | 0 = sin usar (el importe es el % del disponible) |

Todo se cambia en la pestaña **Parámetros** del panel (se guarda en `/data/bot_params.json`).
Cada regla se puede desactivar.

### Máximo de posiciones

Con un **máximo de posiciones** N mayor que 0, la cuenta se reparte en N partes:

- El importe propuesto es **1/N de la cuenta**: tus EUR (libres y en órdenes) más el valor de
  las posiciones de la pestaña Operaciones. Nunca supera los EUR disponibles, ni el máximo
  por orden si has puesto uno.
- Con N posiciones abiertas (las de Operaciones, sin contar stablecoins) no se puede comprar
  hasta que se cierre alguna. Señales muestra cuántas hay abiertas.

En el backtest de un año en 1H, comprar con todo el saldo dejaba al bot con la primera señal
que aparecía, y esa selección salía bastante peor que la media. Con 5–10 posiciones y el
filtro de BTC en 1D, la cuenta quedó cerca de cero (entre −1 % y +1 %) con una caída máxima
del 15–18 %, en un año en que BTC cayó un 44 %.

### Temporalidad superior (desactivada por defecto)

Dos reglas opcionales para no comprar rebotes dentro de una caída mayor. Miran la última vela
**cerrada** de una temporalidad superior (1H, 4H o 1D):

- **El par por encima de su EMA**: el cierre por encima de la EMA (50 por defecto) y, si
  marcas «EMA subiendo», la EMA por encima de la de la vela anterior.
- **BTC por encima de su EMA**: la misma regla con BTC-EUR, como termómetro del mercado.

En el backtest de un año la que mejor salió fue **BTC en 1D sobre su EMA 20**: redujo las
pérdidas a menos de la mitad, sobre todo porque deja al bot fuera de las caídas largas. Aun
así, no llegó a ser rentable.

## Comprar

1. En **Señales** verás tu saldo **disponible en EUR** en OKX. El importe de cada sugerencia
   viene relleno con ese saldo (o con el porcentaje que elijas en Parámetros, y con el máximo
   por orden si pones uno). Cámbialo si quieres y pulsa **Revisar**.
2. La página de confirmación muestra la cuenta (DEMO o DINERO REAL), el precio sugerido, el
   actual, el TP, el SL y la pérdida máxima aproximada.
3. **Confirmar compra** (válido 5 minutos y una sola vez). No se compra si:
   - el importe supera el máximo por orden (si has puesto uno; 0 = sin límite),
   - no hay saldo suficiente en EUR,
   - el precio se ha movido más del desvío máximo desde la sugerencia.

Las órdenes no se reintentan nunca: un reintento tras un corte podría comprar dos veces.

## Claves de OKX

- Crea las claves en **Demo trading** mientras `okx_demo` esté activado.
- Permisos **Read + Trade**. Nunca Withdraw.
- Vincúlalas a la IP pública de Home Assistant.

Sin claves, el panel funciona igual pero solo muestra señales.

## Avisos por Telegram

El bot avisa al canal de Telegram de:

- **Sugerencias nuevas** tras cada análisis (solo los pares que no estaban sugeridos en el
  anterior; tras reiniciar la app, todas).
- **Compra ejecutada**: cantidad, precio medio, importe, TP y SL, y cualquier advertencia.
- **TP o SL ejecutado** en OKX, con el resultado aproximado (al precio de disparo, sin
  comisiones). Se comprueba tras cada análisis y al pulsar **Actualizar estado desde OKX**.
- **Errores**: análisis fallido (una vez, hasta que cambie) u orden rechazada por OKX.

Rellena `telegram_bot_token` (el token del bot) y `telegram_chat_id` (el chat id del canal,
p. ej. `-1001234567890`; el bot tiene que ser administrador del canal). Vacías = sin avisos.
Cómo obtener el chat id: [guía de Telegram](https://github.com/jmanera/ha-trading-helper/blob/main/docs/telegram.md).
Los avisos no son recomendaciones: comprar sigue exigiendo tu confirmación en el panel.

## Operaciones

La pestaña **Operaciones** muestra **todas las posiciones abiertas de tu cuenta de OKX**, no
solo las del bot: cada moneda distinta del EUR con su cantidad, precio y valor en EUR, el
resultado, si la abrió el bot o no y los TP/SL que tiene puestos en OKX (o «Sin protección»).
Las posiciones de menos de 1 € (configurable) se ocultan.

El resultado se muestra en euros y en porcentaje, con el total arriba. Es el mismo que muestra
OKX: su resultado no realizado frente a su coste medio, que OKX da en dólares y aquí se pasa a
euros al precio USDT/EUR. Solo si OKX no da la cifra se calcula desde la compra del bot.
Cada par enlaza a su gráfico en OKX. La pestaña se actualiza
sola cada minuto, con 3 peticiones a OKX muy por debajo de sus límites.

Debajo está el historial de compras del bot con el estado de su OCO (`live`, `effective`
cuando saltó el TP o el SL, `canceled`). Pulsa **Actualizar estado desde OKX** para releerlo.
