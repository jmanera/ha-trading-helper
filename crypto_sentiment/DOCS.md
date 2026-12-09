# Sentimiento Cripto

Reúne en Home Assistant lo que suele mover el mercado cripto y que hoy está repartido entre
varias apps: el **índice de miedo y codicia**, **noticias con los votos** alcistas y bajistas
de la comunidad, **eventos de cada moneda** (listados, desbloqueos, actualizaciones), el
**calendario de la Fed** y los **datos macro** de alto impacto, el **funding** y la proporción
**long/short** de los perpetuos de OKX, y un **indicador agregado** que los resume.

> **No es asesoramiento financiero.** Todo es información orientativa: describe el ánimo del
> mercado, no predice precios ni dice qué comprar o vender. Las lecturas extremas a menudo
> preceden a giros.

## Requisitos

- App **Mosquitto broker** e integración **MQTT**. Las credenciales se toman del Supervisor.
- Nada más: sin claves funcionan miedo y codicia, Fed, calendario macro, posicionamiento y el
  indicador agregado.

## Claves opcionales (gratuitas)

| Fuente | Para qué | Cómo conseguirla | Opción |
|---|---|---|---|
| [CryptoPanic](https://cryptopanic.com/developers/api/) | titulares con votos y balance alcista/bajista | crea una cuenta, entra en *Developers → API* y copia el *auth token* del plan gratuito | `cryptopanic_token` |
| [CoinMarketCal](https://coinmarketcal.com/en/developer/register) | próximos eventos de cada moneda | regístrate como desarrollador y copia la *API key* del panel | `coinmarketcal_key` |

Sin ellas, sus sensores dicen “sin clave” y el panel explica qué falta; el resto sigue igual.
El plan gratuito de CryptoPanic tiene una cuota mensual pequeña: por eso las noticias se
piden cada 3 horas (`news_refresh_minutes`, unas 240 consultas al mes). Si tu plan permite
más, baja el intervalo. Si CryptoPanic cambia la dirección de su API para tu plan, ajusta
`cryptopanic_plan` (por defecto `developer`).

## Fuentes y ritmo

| Sensor | Fuente | Cada | Notas |
|---|---|---|---|
| `sensor.crypto_sentiment_miedo_codicia` | alternative.me `/fng/` | 60 min | 0-100, clasificación, ayer, hace 7 y 30 días e histórico de 31 días. No es el índice de CoinGecko que muestra la app Fundamentales: otra fórmula, otros valores |
| `sensor.crypto_sentiment_noticias` | CryptoPanic | 180 min | estado Alcista / Neutral / Bajista; atributos con los 10 últimos titulares |
| `sensor.crypto_sentiment_eventos` | CoinMarketCal | 360 min | nº de eventos desde ayer; los 10 más próximos con categoría y confianza |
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
- **Noticias** (30 %): `(alcistas − bajistas) / (alcistas + bajistas)`, solo con 3 o más
  titulares con voto claro. Un titular es alcista o bajista si tiene al menos 2 votos y
  ganan los positivos o los negativos.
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
