# ADR 0005: Sentimiento Cripto

Fecha: 2026-12-09 · Estado: propuesta

## Contexto

Queremos ver en un solo panel de Home Assistant lo que hoy está repartido entre CryptoPanic
(noticias con votos), CoinMarketCal (eventos de cada moneda), Investing.com (calendario macro),
CoinGlass (funding y long/short) y el índice de miedo y codicia.

Probamos las fuentes el 9/12/2026:

- **alternative.me** `/fng/`: gratis, sin clave, con histórico.
- **OKX** público: `public/funding-rate` y `rubik/stat/contracts/long-short-account-ratio`,
  sin clave. CoinGlass tiene una API de pago.
- **Forex Factory** `ff_calendar_thisweek.json`: gratis y sin clave, solo la semana en curso;
  responde 429 con `retry-after: 300` si se le pregunta seguido. Investing.com no tiene API.
- **CryptoPanic** y **CoinMarketCal**: necesitan clave. La API de CryptoPanic solo tiene
  planes de pago; las otras fuentes de noticias con sentimiento tampoco son gratuitas ya
  (CoinDesk Data retiró su plan gratuito el 21/5/2026; las noticias de Alpha Vantage son
  Premium). GDELT es gratis, pero mezcla noticias sin relación, limita a una consulta cada
  5 s y su tono mide el lenguaje, no si la noticia es alcista.
- **CoinMarketCal** migró a la API v2 (`api.coinmarketcal.com/v2/events`; el antiguo
  `developers.coinmarketcal.com` ya no resuelve). Su plan Free da 3.000 consultas al mes y
  los eventos de los 7 días siguientes.
- **RSS** de CoinDesk, Cointelegraph y Decrypt: gratis y sin clave, solo titulares. CoinDesk
  responde 429 a agentes que imitan un navegador; con un User-Agent propio responde.
- **Fed**: no hay API del calendario; lo publica federalreserve.gov (2027 revisado el
  12/11/2026).

## Decisiones

1. **Quinta app, `crypto_sentiment`**, código en `src/ha_trading_helper/sentiment/`. Publica
   sensores por **MQTT Discovery**, como el Monitor intradía, y el panel es Lovelace con
   tarjetas estándar (`dashboards/sentimiento_cripto.yaml`): así los datos sirven también para
   automatizaciones (avisar el día de la Fed, por ejemplo) y para la tablet.
2. **Claves opcionales**: sin ellas funciona todo salvo los eventos. Las noticias son, por
   defecto, titulares RSS **sin sentimiento**, que no cuentan en el indicador; con un token de
   CryptoPanic (de pago) pasan a ser noticias con votos y entran en el cálculo. No inventamos
   un sentimiento por palabras clave: sería ruido presentado como dato.
3. **Un reloj por fuente** y respuestas crudas guardadas en `/data/sentiment.json`: los
   reinicios no gastan cuota y un cambio en el cálculo se ve sin volver a preguntar. Una fuente
   que falla conserva su último dato y se reintenta a los 30 min.
4. **Fed como lista fija** con zona horaria de Nueva York; la hora de España sale de las zonas
   horarias, no de sumar 6 horas.
5. **Índice de alternative.me**, no el de CoinGecko de la app Fundamentales (ADR 0004): aquí
   interesa su histórico gratuito. Se nombra la fuente en el sensor y en el panel para no
   confundirlos.
6. **Indicador agregado orientativo** (`score.py`): media ponderada de miedo y codicia (50 %),
   balance de votos de noticias (30 %) y funding (20 %), con los pesos de lo que falte
   repartidos. Los umbrales son criterio, sin validación con precios: describe, no predice, y
   se dice en cada sitio donde aparece.

## Consecuencias

- La lista de la Fed hay que ampliarla a mano cuando se publique el calendario de 2028.
- El calendario macro solo ve la semana en curso: al final de la semana aún no aparecen los
  datos de la siguiente.
- Los atributos se recortan (10 titulares, 10 eventos, 15 datos macro) para quedar lejos del
  límite de 16 KiB del registro de Home Assistant.
