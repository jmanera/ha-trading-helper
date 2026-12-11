# Monitor intradía

Vigila los pares más líquidos de OKX en velas de 5 y 15 minutos, avisa cuando pasa algo
fuera de lo normal y, a la vez, **mide en papel** dos reglas intradía fijas frente a un
control al azar. Además, **analiza bajo demanda** la moneda que le indiques en su par USDC. **No compra ni vende nada** y no necesita claves de OKX. No es
asesoramiento financiero.

## Requisitos

- App **Mosquitto broker** e integración **MQTT**. Las credenciales se toman del Supervisor.

## Alertas (ajustables cuando quieras)

Cada 5 minutos, al cerrar la vela, la app puede avisar de:

- **Volumen**: una vela de 5 min con `volume_spike` veces el volumen normal.
- **Movimiento**: una vela de 15 min cuyo cuerpo supera `move_atr` veces su rango habitual.
- **Máximo / mínimo de 24 h**: una vela de 5 min que cierra fuera del rango del último día.
- **Cambio de mercado**: BTC cruza su media de 50 horas.

Como mucho una alerta del mismo tipo y par cada `cooldown_minutes`. Cambiar estas opciones
no afecta a la medición.

## Medición (no se toca durante la prueba)

Las reglas A (ruptura con impulso, 15 min) y B (rebote tras caída, 5 min) están fijadas en el
código desde el primer día; cada una tiene un **control al azar** que entra a la vez en un par
elegido al azar con las mismas salidas. Las operaciones se simulan con costes realistas
(0,10 % de comisión y 0,05 % de deslizamiento por lado). Detalle y criterio:
`docs/research/intraday.md` del repositorio.

Una regla **cumple** si, tras al menos 28 días y 100 operaciones, gana de media tras costes y
supera a su control con un 95 % de confianza. Hasta entonces verás «Midiendo».

No tienes que hacer nada: solo dejar la app en marcha. Si Home Assistant se reinicia o se
corta la conexión, al volver la app descarga las velas que faltan, las procesa en orden y
apunta el corte en `sensor.intraday_monitor_estado`.

## Analizar una moneda

Escribe una moneda en **`text.intraday_monitor_analizar`** (por ejemplo `SOL`; también vale
`SOL-USDC` o `solusdc`) y pulsa Intro. La app analiza siempre el par **en USDC** de OKX y en
unos segundos deja el resultado en `sensor.intraday_monitor_analisis`. Si OKX no tiene el par,
lo dice ahí mismo.

**Tendencia en 4 temporalidades: 15 min, 1 h, 4 h y 1 día.** En cada una votan cinco señales:
precio frente a la EMA 50, EMA 20 frente a EMA 50, EMA 50 frente a EMA 200, signo del
histograma del MACD y +DI frente a −DI. Con al menos el 75 % a favor es **alcista** o
**bajista**. Si el ADX(14) está por debajo de 20 es **lateral**: no hay fuerza.

**Plan.** En spot solo se puede comprar, así que:

- Si 4 h es bajista, o lo es el día y 4 h no es alcista: **esperar**, con el nivel que cambiaría
  el panorama (la EMA 50 de 4 h).
- Si ni 4 h ni 1 h son alcistas: **esperar** a que rompa el máximo de 1 h.
- Si 1 h es alcista y el precio está cerca de su EMA 20: **comprar a mercado**.
- Si 1 h es alcista pero el precio está estirado (más de 1 ATR sobre la EMA 20) o el RSI pasa
  de 70: **comprar en retroceso**, con una orden limitada en la EMA 20 de 1 h.
- Si 4 h es alcista y 1 h todavía no: **comprar en ruptura**, con una orden stop sobre el
  máximo de las últimas 20 velas de 1 h.

Niveles (sobre el ATR de 1 h):

- **Stop**: el más bajo de estos dos: 1,5 ATR bajo la entrada o 0,25 ATR bajo el mínimo de las
  últimas 10 velas. Nunca a más de 3 ATR.
- **TP1** a 1,5 veces el riesgo (R): cerrar la mitad y subir el stop a la entrada.
- **TP2** a 3 R para la otra mitad, **o** un **trailing stop** a 3 ATR del máximo alcanzado.
- Las órdenes limitadas y stop valen 12 horas.

También avisa de lo que conviene saber, como una diaria bajista, una resistencia de 4 h antes
del TP1 o un stop de más del 8 %.

**Seguimiento en papel.** Cada plan con entrada se guarda y, cada 5 minutos, se repasa con las
velas de 15 min: si se llenó la orden y qué tocó antes, el stop o los objetivos. Se calculan las
dos formas de cerrar la segunda mitad (TP2 fijo y trailing) con los mismos costes que la
medición. Un plan termina a las 72 horas como mucho. El resultado se ve en
`sensor.intraday_monitor_planes`. Como las monedas las eliges tú, no es una medición
independiente como la de las reglas A y B, pero dice si la receta te está sirviendo.

Es una receta fija, no asesoramiento financiero. La app no envía órdenes.

## Entidades

- `event.intraday_monitor_alerta`: un evento por alerta (tipo, par, texto, precio).
- `sensor.intraday_monitor_alertas_24h`: número de alertas del último día y las últimas 10.
- `sensor.intraday_monitor_regla_a`, `..._regla_a_azar`, `..._regla_b`, `..._regla_b_azar`:
  operaciones cerradas; en los atributos, aciertos, media tras costes, intervalo, veredicto y
  las últimas operaciones.
- `sensor.intraday_monitor_estado`: salud, pares vigilados, versión de las reglas y cortes.
- `text.intraday_monitor_analizar`: moneda que quieres analizar (par USDC).
- `sensor.intraday_monitor_analisis`: el último análisis. En los atributos, la tendencia por
  temporalidad (`temporalidades`) y el plan (`plan`: entrada, stop, TP1, TP2, trailing, avisos).
- `sensor.intraday_monitor_planes`: número de planes guardados. En los atributos, cuántos
  están pendientes, abiertos, cerrados o caducados, el resultado medio en R con TP fijo y con
  trailing, y los últimos 10.

Panel de ejemplo: `dashboards/intraday_monitor.yaml` en el repositorio.

## Avisos por Telegram

Las alertas de cada ciclo de 5 minutos se envían juntas, en un mensaje, al canal de Telegram.
Rellena `telegram_bot_token` (el token del bot) y `telegram_chat_id` (el chat id del canal,
p. ej. `-1001234567890`; el bot tiene que ser administrador del canal). Vacías = sin avisos.
Cómo obtener el chat id: [guía de Telegram](https://github.com/jmanera/ha-trading-helper/blob/main/docs/telegram.md).
La automatización `dashboards/automations/intraday_monitor.yaml` es la alternativa sin canal;
con el canal configurado, no la uses o recibirás cada alerta dos veces.

## Datos

En `/data`: `intraday.db` (SQLite) con las operaciones en papel, el progreso de cada serie de
velas, las alertas, los cortes y los planes del análisis con su seguimiento.
