# Sentimiento Cripto

Reúne en Home Assistant lo que suele mover el mercado cripto y que hoy está repartido entre
varias apps: el **índice de miedo y codicia**, los **titulares** de los medios cripto (o, con
CryptoPanic de pago, las noticias con los votos alcistas y bajistas de la comunidad), los
**eventos de cada moneda** (listados, desbloqueos, actualizaciones), el
**calendario de la Fed** y los **datos macro** de alto impacto, el **funding** y la proporción
**long/short** de los perpetuos de OKX, y un **indicador agregado** que los resume.

> **No es asesoramiento financiero.** Todo es información orientativa: describe el ánimo del
> mercado, no predice precios ni dice qué comprar o vender. Las lecturas extremas a menudo
> preceden a giros.

## Requisitos

- App **Mosquitto broker** e integración **MQTT**. Las credenciales se toman del Supervisor.
- Nada más: sin claves funcionan miedo y codicia, titulares, Fed, calendario macro,
  posicionamiento y el indicador agregado.

## Noticias

**Sin clave (por defecto):** titulares de los feeds RSS de CoinDesk, Cointelegraph y Decrypt
(`news_feeds`), cada 30 minutos, solo los que nombran alguna moneda de `news_currencies`
(BTC y ETH: “bitcoin”, “ethereum”, “ether”... en el título o las categorías). Son **solo
titulares, sin sentimiento**: no cuentan en el indicador agregado.

Las fuentes de noticias con sentimiento ya no son gratuitas (comprobado el 9/12/2026): la API
de CryptoPanic solo tiene planes de pago (desde 50 $/semana), CoinDesk Data retiró su plan
gratuito el 21/5/2026 y las noticias de Alpha Vantage son Premium.

**Con CryptoPanic (de pago):** pon el *auth token* de tu panel de API en `cryptopanic_token`
y, en `cryptopanic_plan`, la parte de la dirección de la API de tu plan (por defecto
`growth`). Las noticias pasan a llevar los votos de la comunidad, el panel muestra el balance
alcista/bajista y cuentan en el indicador. Se piden cada 3 horas (`news_refresh_minutes`,
unas 240 consultas al mes) para no agotar la cuota.

## Clave opcional de eventos

Los eventos de cada moneda salen de la API v2 de [CoinMarketCal](https://coinmarketcal.com/developer/signup):
crea una cuenta de desarrollador con el plan **Free**, copia la *API key* de tu panel
(*Dashboard*) y ponla en `coinmarketcal_key`. El plan Free da 3.000 consultas al mes y los
eventos de los **próximos 7 días**, sin puntuación de impacto; la app consulta cada 6 horas
(unas 120 al mes). Para filtrar por monedas, `events_coins` usa los *slugs* de CoinMarketCal
(`bitcoin`, `ethereum`), no los símbolos. Cuando la fecha de un evento es estimada, el panel
muestra la redacción de la fuente (“Antes del 31 dic 2026”) en vez del día. Sin clave, el
sensor de eventos queda sin valor y el panel explica qué falta.

## Fuentes y ritmo

| Sensor | Fuente | Cada | Notas |
|---|---|---|---|
| `sensor.crypto_sentiment_miedo_codicia` | alternative.me `/fng/` | 60 min | 0-100, clasificación, ayer, hace 7 y 30 días e histórico de 31 días. No es el índice de CoinGecko que muestra la app Fundamentales: otra fórmula, otros valores |
| `sensor.crypto_sentiment_noticias` | RSS o CryptoPanic | 30 / 180 min | con RSS, estado “Solo titulares”; con CryptoPanic, Alcista / Neutral / Bajista. Atributos con los 10 últimos titulares |
| `sensor.crypto_sentiment_eventos` | CoinMarketCal v2 | 360 min | nº de eventos próximos; los 10 más cercanos con categoría (e impacto en planes Pro) |
| `sensor.crypto_sentiment_fed` | lista fija (federalreserve.gov) | — | marca de tiempo de la próxima decisión; texto con la hora de España y rueda de prensa |
| `sensor.crypto_sentiment_macro` | Forex Factory (semana en curso) | 240 min | datos de alto impacto de `macro_countries` (USD: IPC, empleo, Fed...) |
| `sensor.crypto_sentiment_funding_btc` / `_eth` | OKX público | 15 min | % por periodo de 8 h del perpetuo USDT |
| `sensor.crypto_sentiment_long_short_btc` / `_eth` | OKX público | 15 min | cuentas en largo / cuentas en corto, última hora |
| `sensor.crypto_sentiment_indice` | calculado | — | 0-100, lectura Alcista / Neutral / Bajista y su explicación |
| `sensor.crypto_sentiment_estado` | — | — | diagnóstico: última respuesta y error de cada fuente |

Cada fuente se consulta solo cuando su última respuesta es más antigua que su intervalo. Las
respuestas se guardan en `/data/sentiment.json`, así un reinicio no gasta cuota. Si una
fuente falla, se mantiene su último dato (el panel muestra su antigüedad y el error), se
reintenta a los 30 minutos y las demás siguen funcionando.

## Reuniones de la Fed

Fechas comprobadas en federalreserve.gov el 9/12/2026: calendario de 2026 y el de 2027
revisado el 12/11/2026 (sin reunión en diciembre; la de octubre de 2027 solo trata de
estrategia y no decide tipos, así que no cuenta como “próxima decisión”). La decisión se
anuncia a las 14:00 de Nueva York y la rueda de prensa empieza a las 14:30: en España,
normalmente las 20:00 y las 20:30, y una hora antes en las semanas de marzo y finales de
octubre en las que solo uno de los dos países ha cambiado la hora. La lista vive en
`src/ha_trading_helper/sentiment/calendar.py` y hay que ampliarla cuando la Fed publique el
calendario de 2028.

## Indicador agregado (orientativo)

Tres componentes, cada uno de −1 (bajista) a +1 (alcista):

- **Miedo y codicia** (peso 50 %): `(índice − 50) / 50`.
- **Noticias** (30 %), solo con CryptoPanic: `(alcistas − bajistas) / (alcistas + bajistas)`,
  con 3 o más titulares con voto claro. Un titular es alcista o bajista si tiene al menos 2
  votos y ganan los positivos o los negativos. Los titulares RSS no tienen votos: con ellos el
  indicador usa miedo y codicia (≈ 71 %) y funding (≈ 29 %).
- **Funding** (20 %): media del funding de las monedas; 0,01 % por 8 h es neutro y cada
  0,03 % por encima suma +1 (largos pagando mucho), por debajo resta.

Si falta un componente, su peso se reparte entre los demás. Resultado: `50 + 50 × media
ponderada`. Desde 60, **Alcista**; hasta 40, **Bajista**; en medio, **Neutral**. El long/short
de cuentas se muestra pero no entra en el cálculo: en OKX está casi siempre por encima de 1.

## Panel

Copia [`dashboards/sentimiento_cripto.yaml`](../dashboards/sentimiento_cripto.yaml) en
*Ajustes → Paneles → Añadir panel → Nuevo panel desde cero → ⋮ → Editar → ⋮ → Editor de
configuración sin procesar*. Solo usa tarjetas estándar (vista de secciones, gauge, markdown,
entidades, historial). Si cambias `positioning_coins`, ajusta las entidades de funding y
long/short en la tarjeta de posicionamiento.

## Desde la línea de comandos

```bash
uv run ha-trading-helper sentiment status   # consulta las fuentes y muestra cada sensor, sin MQTT
uv run ha-trading-helper sentiment serve    # servicio con MQTT, como en Home Assistant
```
