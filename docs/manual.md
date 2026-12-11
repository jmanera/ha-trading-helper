# Manual de uso

Guía completa de las apps de Home Assistant del repositorio. Para una visión general con
capturas, mira el [README](../README.md).

> No es asesoramiento financiero. Las criptomonedas pueden perder gran parte de su valor y los
> resultados pasados no garantizan los futuros.

**Contenido**

- [Señales: cómo funciona](#señales-cómo-funciona)
- [Entidades en Home Assistant](#entidades-en-home-assistant)
- [Avisos en un canal de Telegram](#avisos-en-un-canal-de-telegram)
- [Operar desde Telegram](#operar-desde-telegram)
- [Monitor intradía](#monitor-intradía-segunda-app)
- [Bitácora OKX](#bitácora-okx-tercera-app)
- [Esfera para el reloj](#esfera-para-el-reloj)
- [Uso en local](#uso-en-local)
- [Instalación en Home Assistant](#instalación-en-home-assistant-app-local)
- [Desarrollo](#desarrollo)

## Señales: cómo funciona

1. **Universo**: pares de OKX en la moneda de cotización elegida (USDC por defecto; también
   USDT o EUR) con volumen 24 h ≥ 5 M USD y spread ≤ 0,2 %, sin stablecoins ni acciones
   tokenizadas (o una lista fija de pares). BTC en esa moneda es la referencia de mercado.
2. **Datos**: velas de los endpoints públicos de OKX v5 (4 h por defecto; configurable entre
   1 h y 1 día, siempre alineadas a UTC), solo velas cerradas (`confirm=1`), caché incremental
   en Parquet.
3. **Puntuación 0-100** sumando evidencias (pesos configurables):

   | Evidencia | Condición | Puntos |
   |---|---|---:|
   | Tendencia | Cierre > EMA 50 > EMA 200 | 25 |
   | Momentum | Histograma MACD cruza a positivo (últimas 3 velas) | 20 |
   | RSI | RSI(14) sale hacia arriba de la zona 30-45 | 15 |
   | Ruptura | Cierre supera el máximo de las 20 velas anteriores | 15 |
   | Volumen | Volumen ≥ 1,5 × media de 20 velas | 10 |
   | Fuerza relativa | Rendimiento 30 velas > el de BTC | 15 |

4. **Acción**: `ENTRAR` si puntuación ≥ 70 y BTC está sobre su EMA 200; `SALIR` si marcaste
   una posición y el cierre pierde el trailing stop (2,5 × ATR) o la EMA 50; si no, `ESPERAR`.
5. **Riesgo**: stop a 2 × ATR, objetivos a 1,5R y 3R, tamaño para arriesgar el 1 % del capital
   simulado (máximo 3 posiciones).
6. **Validación**: un backtest walk-forward con las **mismas reglas**, comisiones y
   deslizamiento. Un `ENTRAR` solo cuenta como *alerta* si la estrategia fue rentable fuera de
   muestra (n ≥ 30, esperanza > 0, factor de beneficio ≥ 1,1). Si no, la señal es informativa.
   Con el universo automático, la validación lo reconstruye **vela a vela**: descarga todos
   los pares de la moneda de cotización y en cada vela solo deja entrar a los `max_pairs` con
   más volumen medio de los 30 días anteriores (y al menos `min_volume_24h_usdt` al día). Así
   no se valida solo con las monedas que hoy son líquidas porque subieron (sesgo de
   supervivencia). Los pares que OKX ya retiró no se pueden descargar, así que queda algo de
   sesgo. Con `pairs` fijos se validan esos pares tal cual.

Resultados actuales: [docs/validation.md](validation.md). Decisiones de diseño:
[docs/adr/](adr/).

## Entidades en Home Assistant

Todas bajo el dispositivo **HA Trading Helper**:

| Entidad | Estado | Atributos |
|---|---|---|
| `sensor.ha_trading_helper_mejor_oportunidad` | par mejor situado | acción, puntuación, motivos, explicación, niveles, ranking top 10 |
| `image.ha_trading_helper_mejor_oportunidad_grafico` | gráfico de velas del par mejor situado | |
| `sensor.ha_trading_helper_<par>_puntuacion` | 0-100 | `accion`, `motivos`, `explicacion`, `niveles`, `validacion`, `alerta`, `vigilar` |
| `binary_sensor.ha_trading_helper_<par>_entrada` | on si ENTRAR | |
| `sensor.ha_trading_helper_estado` | ok / degradada / error | última vela, errores, validación |

El panel **Señales cripto** ([dashboards/ha_trading_helper.yaml](../dashboards/ha_trading_helper.yaml))
usa solo tarjetas estándar, y hay una automatización de ejemplo que avisa al móvil cuando un
par pasa a ENTRAR o SALIR ([dashboards/automations/](../dashboards/automations/)).

**Explicación para no expertos.** Cada señal trae en `explicacion` una lista de ideas
(`i` icono, `t` título, `d` texto) que cuenta en lenguaje llano por qué se decidió así: si el
precio va hacia arriba, si ha roto un máximo, si hay mucho volumen… y siempre termina con lo
que dice la validación. Se genera a partir de las mismas reglas que deciden la señal, sin IA,
así que no puede afirmar nada que los indicadores no vean.

**Gráfico.** En cada vela la app dibuja las últimas 120 velas del par mejor situado con todo lo
que miran las reglas: medias de 50 y 200 velas, máximo de 20 velas, velas con ENTRAR, stop y
objetivos, volumen, RSI y MACD, cada panel con una leyenda corta. Se publica como entidad
`image` y el panel lo muestra junto a la explicación; los avisos de ejemplo lo adjuntan cuando
tratan del par mejor situado.

## Avisos en un canal de Telegram

Cada app envía sus avisos a un canal de Telegram con el token y el chat id de sus opciones
(`telegram_bot_token`, `telegram_chat_id`); el bot tiene que ser administrador del canal.
Señales ENTRAR/SALIR, alertas intradía, operaciones nuevas de la bitácora y sugerencias,
compras, TP/SL y errores del Trading Bot. Configuración y detalle: [docs/telegram.md](telegram.md)
y [ADR 0007](adr/0007-avisos-canal-telegram.md).

## Operar desde Telegram

Opcional y desactivado por defecto (`trading_enabled: false`). Con la integración de
Telegram en Home Assistant y las automatizaciones de
[dashboards/automations/ha_trading_helper_telegram.yaml](../dashboards/automations/ha_trading_helper_telegram.yaml):

1. El aviso de **ENTRAR** trae un botón **Comprar**: el bot pregunta el importe, lo escribes
   (p. ej. `150`) y pide **Confirmar** antes de enviar una orden a mercado.
2. Tras comprar deja en OKX un **stop-loss** al nivel de la señal (2×ATR), que protege aunque
   Home Assistant esté caído, y registra la posición para que el aviso de **SALIR** funcione.
3. El aviso de **SALIR** trae un botón **Vender** (también con confirmación). `/posiciones`
   lista lo abierto.

Requisitos de OKX: una clave API con permiso **solo de Trade** (nunca *Withdraw*), vinculada a
la IP de tu casa; empieza con claves de **Demo trading** (`okx_demo: true`, dinero ficticio).
Hay un importe máximo por orden (`max_order_amount`). Diseño: [ADR 0002](adr/0002-trading-from-telegram.md).

**Compras bloqueadas sin validación positiva.** Con `require_validation: true` (por defecto)
el bot rechaza cualquier compra mientras el walk-forward no sea positivo, que es la situación
actual; vender una posición abierta sigue funcionando siempre. Se comprueba al pulsar
**Comprar** y otra vez al **Confirmar**. Para probar el flujo en Demo trading puedes poner
`require_validation: false`, que también convierte en alertas los ENTRAR no validados.

## Monitor intradía (segunda app)

[intraday_monitor/](../intraday_monitor/) es una segunda app del mismo repositorio. Cada 5 minutos
consulta a OKX los pares más líquidos (por defecto 20 en USDT) y:

- **Avisa** de lo que se sale de lo normal: volumen anómalo, movimientos bruscos en 15 min,
  máximos o mínimos de 24 h y cambios de mercado (BTC cruzando su media de 50 horas). Los
  umbrales son opciones y se pueden ajustar cuando quieras.
- **Mide en papel** dos reglas intradía fijadas antes de empezar, cada una frente a un control
  que entra al azar, con costes realistas. Tras al menos 28 días y 100 operaciones dice si
  alguna tiene ventaja de verdad (B llega antes; A necesitará unas 6 semanas). Reglas y criterio: [docs/research/intraday.md](research/intraday.md).
- **Analiza bajo demanda** la moneda que escribas en `text.intraday_monitor_analizar` (siempre
  en su par USDC): tendencia en 15 min, 1 h, 4 h y 1 día, y un plan de compra con entrada,
  stop, TP1/TP2 y trailing stop, o «esperar» si el fondo es bajista. Cada plan se sigue en
  papel para saber, con el tiempo, si la receta funciona. Detalle en
  [intraday_monitor/DOCS.md](../intraday_monitor/DOCS.md).

No opera ni necesita claves. Si se corta, al volver recupera de OKX las velas que faltan y las
procesa en orden. `ha-trading-helper intraday status` resume la medición desde la base de datos
local. Panel y aviso de ejemplo: [dashboards/intraday_monitor.yaml](../dashboards/intraday_monitor.yaml)
y [dashboards/automations/intraday_monitor.yaml](../dashboards/automations/intraday_monitor.yaml).

## Bitácora OKX (tercera app)

[okx_journal/](../okx_journal/) es un panel de **tu** cuenta spot de OKX que se abre desde la barra
lateral de Home Assistant. Usa una clave de API **de solo lectura**: no opera ni mueve nada.

- **Hoy**: valor de la cuenta, resultado del día y desde el inicio, comisiones y reparto por
  activo.
- **Posiciones**: cantidad, coste medio FIFO, invertido, valor y resultado neto de comisiones
  (las pagadas al comprar y la que pagarías al vender), con cada compra abierta (maker o
  taker, % pagado), las órdenes abiertas y los bots grid.
- **Órdenes**: las abiertas, con su distancia al precio actual, importe y comisión estimada,
  y el historial de ejecutadas y canceladas con filtros.
- **Rendimiento**: cualquier periodo (7 d, 30 d, mes, año, todo o fechas libres) con resultado
  neto sin contar el dinero aportado, rentabilidad ponderada en el tiempo, caída máxima, curva
  del valor frente a lo aportado, resultado diario y tabla mensual.
- **Activos**: cada valor en el que has invertido y lo que te ha aportado, con aciertos y
  tiempo medio en posición.
- **Bitácora**: órdenes y movimientos con filtros y notas propias.

Guarda el histórico en MariaDB (la app oficial de Home Assistant) o en SQLite, porque la API de
OKX solo da los últimos 3 meses y no guarda el valor pasado de la cuenta. Detalle:
[okx_journal/DOCS.md](../okx_journal/DOCS.md) y [docs/adr/0003-bitacora-okx.md](adr/0003-bitacora-okx.md).

```bash
# .env: HTH_OKX_API_KEY, HTH_OKX_API_SECRET, HTH_OKX_PASSPHRASE, HTH_OKX_DOMAIN=eea.okx.com
uv run ha-trading-helper journal sync     # trae los datos una vez
uv run ha-trading-helper journal status   # resumen desde la base de datos
make journal                              # panel en http://localhost:8099
```

## Sentimiento Cripto (quinta app)

[crypto_sentiment/](../crypto_sentiment/) publica por MQTT los sensores
`sensor.crypto_sentiment_*`: miedo y codicia (alternative.me), titulares RSS de medios cripto
(o noticias con votos con un plan de pago de CryptoPanic), eventos cripto (CoinMarketCal,
clave opcional), próxima decisión de la Fed con hora de España, datos macro de alto impacto
(Forex Factory), funding y long/short de BTC y ETH (OKX) y un indicador agregado 0-100
**orientativo**. Panel: [dashboards/sentimiento_cripto.yaml](../dashboards/sentimiento_cripto.yaml).
Fuentes, ritmos, claves y cálculo: [crypto_sentiment/DOCS.md](../crypto_sentiment/DOCS.md);
decisiones: [ADR 0005](adr/0005-sentimiento-cripto.md).

```bash
uv run ha-trading-helper sentiment status   # consulta las fuentes y muestra cada sensor, sin MQTT
```

## Esfera para el reloj

La esfera **Bitácora OKX** para Wear OS muestra en el reloj la hora, la fecha, el valor de la
cuenta, el resultado de hoy (verde, rojo o blanco) y las posiciones abiertas, con los sensores de la Bitácora a
través de la app de Home Assistant para el reloj. Se actualiza cada 15 minutos.

```bash
export ANDROID_HOME=$HOME/Android/Sdk
make wear-install   # con el reloj conectado por adb
```

Instalación paso a paso, cómo asignar los sensores y cómo añadir más apps de reloj:
[wear/README.md](../wear/README.md).

## Uso en local

Requisitos: [uv](https://docs.astral.sh/uv/) (instala Python 3.12 por ti) y Docker para el
stack completo.

```bash
uv sync                                   # dependencias
make check                                # lint + tipos + tests + auditoría
uv run ha-trading-helper scan             # ranking con motivos (sin Home Assistant)
uv run ha-trading-helper backtest --pair SOL-USDC --years 2 --trades
uv run ha-trading-helper validate --years 2   # walk-forward -> .data/validation-usdc-4h.json
```

Stack completo (Mosquitto + Home Assistant + la app):

```bash
cp .env.example .env
make up                                   # docker compose up --build -d
# http://localhost:8123 -> onboarding -> añadir integración MQTT con broker "mosquitto"
```

Toda opción se puede fijar con variables `HTH_<NOMBRE>` (ver `.env.example`) o, dentro de
Home Assistant, desde la pestaña de configuración de la app.

## Instalación en Home Assistant (app local)

```bash
make app-bundle          # crea una carpeta por app en dist/ (también dist/crypto_sentiment/)
```

1. Copia las carpetas que quieras de `dist/` a la carpeta de apps locales de Home Assistant:
   `/addons/` (Samba, Filebrowser) o `/local_apps/` por SSH en versiones recientes.
2. *Ajustes → Apps → Tienda de apps → ⋮ → Buscar actualizaciones*; aparecen en *Apps locales*.
3. Instala, revisa las opciones y arranca. La primera instalación construye la imagen en tu
   equipo (unos 5 minutos en una Raspberry Pi 4).

| App | Necesita | Después de instalar |
|---|---|---|
| **HA Trading Helper** | app **Mosquitto broker** e integración MQTT | copia `dashboards/ha_trading_helper.yaml` como panel nuevo y adapta `notify.notify` en la automatización de ejemplo |
| **Monitor intradía** | Mosquitto e integración MQTT | panel `dashboards/intraday_monitor.yaml` y aviso de ejemplo |
| **Bitácora OKX** | clave de OKX de solo lectura; recomendado la app **MariaDB** | crea la base y el usuario en MariaDB, rellena las opciones y activa *Mostrar en la barra lateral* ([guía](../okx_journal/DOCS.md)) |
| **Sentimiento Cripto** | Mosquitto e integración MQTT; opcionales: clave de CoinMarketCal y plan de pago de CryptoPanic | panel `dashboards/sentimiento_cripto.yaml` ([guía](../crypto_sentiment/DOCS.md)) |

Las credenciales de MQTT se obtienen solas del Supervisor. La app de señales, al arrancar,
hace un ciclo, lo repite tras cada cierre de vela (con 4 h: 00, 04, 08, 12, 16
y 20 UTC + 1 min) y recalcula la validación cada domingo (o al arrancar si falta o tiene más de
7 días; la primera descarga de 2 años de histórico tarda unos minutos).

## Desarrollo

```text
src/ha_trading_helper/
  okx/          cliente async (httpx), modelos, limitador de ritmo
  data/         caché Parquet, filtro de universo
  indicators/   EMA, RSI, MACD, ATR, Donchian, volumen relativo (funciones puras)
  strategy/     reglas, puntuación, riesgo, explicación, señal
  backtest/     motor, métricas, walk-forward
  publish/      payloads MQTT Discovery, publicador con last-will
  intraday/     monitor intradía (segunda app)
  sentiment/    Sentimiento Cripto: miedo y codicia, noticias, eventos, Fed, macro, funding
  journal/      bitácora OKX: cliente de solo lectura, base de datos, FIFO, rendimiento, web
  service.py    ciclo de análisis      scheduler.py  modo servicio      cli.py
trading_helper/  intraday_monitor/  okx_journal/  crypto_fundamentals/  crypto_sentiment/  trading_bot/   apps de Home Assistant (config.yaml, Dockerfile, traducciones)
wear/            apps de Wear OS, un módulo de Gradle cada una (okx-journal-face/: la esfera)
```

`indicators/` y `strategy/` no tocan red ni reloj y tienen cobertura del 100 %. La CI
(GitHub Actions) ejecuta lint, mypy estricto, tests (incluida integración con Mosquitto real),
auditoría de dependencias, construye la imagen de las cinco apps para amd64 y arm64, y cada lunes
repite la validación con datos reales de OKX.

Las capturas del README salen de datos inventados, nunca de una cuenta real:

```bash
uv run python docs/demo/demo_journal.py .data/demo.db --serve   # bitácora de demostración en :8099
uv run python docs/demo/demo_chart.py docs/img/signal-chart.png  # gráfico de una señal sintética
```
