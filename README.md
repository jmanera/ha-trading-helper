<div align="center">

# HA Trading Helper

**Cinco apps de Home Assistant y una esfera de reloj para seguir el mercado cripto de OKX,
analizar sus fundamentales y su sentimiento y llevar un diario de tus inversiones, explicadas
en lenguaje llano.**

[![CI](https://github.com/jmanera/ha-trading-helper/actions/workflows/ci.yml/badge.svg)](https://github.com/jmanera/ha-trading-helper/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![Home Assistant](https://img.shields.io/badge/Home%20Assistant-app-18BCF2?logo=homeassistant&logoColor=white)
![Wear OS](https://img.shields.io/badge/Wear%20OS-esfera-4285F4?logo=wearos&logoColor=white)
![mypy strict](https://img.shields.io/badge/mypy-strict-2A6DB2)
![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)
[![Licencia MIT](https://img.shields.io/badge/licencia-MIT-green)](LICENSE)

<img src="docs/img/journal-hoy.png" alt="Bitácora OKX: valor de la cuenta, resultado del día y evolución de 30 días" width="900">

<sub>Bitácora OKX con una cuenta de demostración (datos inventados).</sub>

</div>

> [!WARNING]
> No es asesoramiento financiero. Las criptomonedas pueden perder gran parte de su valor. La
> estrategia de señales **no ha demostrado ventaja** fuera de muestra
> ([validación](docs/validation.md)): las señales son informativas.

## Las apps

<table>
<tr>
<td width="33%" valign="top">

### 📈 Señales cripto

Puntúa de 0 a 100 los pares spot más líquidos de OKX al cerrar cada vela, con seis
evidencias técnicas, y **explica cada señal** punto a punto. Valida la estrategia con un
walk-forward sin sesgo de supervivencia. Opcional: comprar y vender desde Telegram con
confirmación.

</td>
<td width="33%" valign="top">

### ⏱️ Monitor intradía

Vigila velas de 5 y 15 minutos y avisa de volumen anómalo, movimientos bruscos, rupturas de
24 h y cambios de mercado. Al mismo tiempo **mide en papel** dos reglas intradía fijas
frente a un control al azar, para saber si tienen ventaja real. Y, cuando le escribes una
moneda, analiza su par USDC en 4 temporalidades y propone entrada, stop, TP y trailing.

</td>
<td width="33%" valign="top">

### 📒 Bitácora OKX

Panel de **tu cuenta** en la barra lateral de Home Assistant, de solo lectura: posiciones
con coste FIFO y comisiones maker/taker, órdenes abiertas e historial, rendimiento neto de cualquier periodo, resultado
por activo y notas propias en cada operación. Guarda el histórico en MariaDB.

</td>
</tr>
</table>

### 🔎 Análisis fundamental

Todos los pares cripto/USDC de OKX con su cambio y volumen de las últimas 4 horas y, en cada
uno, un **análisis fundamental**: puntuación de 0 a 100, tokenomics, adopción, finanzas,
desarrollo, riesgo de dilución y de liquidez y perspectiva alcista, neutral o bajista, cada
métrica explicada. Una pestaña **Mercado** muestra el índice de miedo y codicia de CoinGecko,
su histórico y la capitalización y dominancia del mercado. Con datos públicos de OKX,
CoinGecko, DefiLlama y GitHub ([cómo puntúa](crypto_fundamentals/DOCS.md)).

### 🌡️ Sentimiento Cripto

Un panel **Sentimiento Cripto** que reúne lo que puede mover el mercado: índice de **miedo y
codicia** (alternative.me) con su histórico, los **titulares** de CoinDesk, Cointelegraph y
Decrypt sobre BTC y ETH, **eventos** de cada moneda (CoinMarketCal), la **próxima reunión de
la Fed** destacada con la hora de España, los **datos macro** de alto impacto (IPC, empleo),
el **funding** y el **long/short** de BTC y ETH en OKX, y un **indicador agregado** alcista,
neutral o bajista que explica de dónde sale. Funciona sin claves; la de CoinMarketCal
(eventos) y un plan de pago de CryptoPanic (noticias con votos) son opcionales
([cómo obtenerlas y cómo calcula](crypto_sentiment/DOCS.md)).
Es **orientativo**: describe el ánimo del mercado, no es una recomendación de inversión.

### 🤖 Trading Bot

Analiza **todos los pares spot en EUR de OKX** al cerrar cada vela de 15m, 30m o 1H con reglas
fijas (precio sobre la EMA 100, RSI, estocástico, MACD y volumen), **sugiere una entrada** y,
si confirmas el importe, compra a mercado y pone en OKX el **take profit y el stop loss** en
una orden OCO. Todos los parámetros se cambian desde el panel. Demo trading por defecto
([cómo funciona](trading_bot/DOCS.md)).

Para saber si las reglas funcionan, `uv run ha-trading-helper bot backtest --dias 30` las pasa
por el historial de OKX con las mismas reglas, TP y SL, comisión y deslizamiento. El informe
separa cada señal según el mercado del momento (ADX 14: lateral, dudoso o en tendencia) y
calcula qué habría pasado con una sola posición a la vez. Con `--set clave=valor` se prueba una
variante sin tocar los parámetros guardados, p. ej. `--set use_stoch=false --set bar=1H`. Con
`--posiciones N` (repetible) simula la cuenta repartida en N posiciones, 1/N en cada compra.

### 📣 Avisos en un canal de Telegram

Señales ENTRAR/SALIR, alertas intradía, operaciones nuevas de la bitácora y los eventos del
Trading Bot (sugerencias, compras, TP/SL y errores) llegan a un canal de Telegram. Cada app
envía directamente con el token y el chat id de sus opciones. [Cómo configurarlo](docs/telegram.md).

### ⌚ Y en la muñeca

La esfera **Bitácora OKX** para Wear OS (probada en un Galaxy Watch 5) muestra el valor de la
cuenta, el resultado de hoy en verde, rojo o blanco, y las posiciones abiertas, con la hora
arriba y la fecha abajo. Toma los datos
de Home Assistant y no necesita ninguna app propia en el móvil. [Cómo instalarla](wear/README.md).

<p align="center"><img src="docs/img/watch-face.png" alt="La esfera Bitácora OKX en un día positivo, uno negativo y uno sin cambios" width="820"></p>

## Capturas

| Rendimiento por periodos | Posiciones con comisiones |
|---|---|
| [![Rendimiento](docs/img/journal-rendimiento.png)](docs/img/journal-rendimiento.png) | [![Posiciones](docs/img/journal-posiciones.png)](docs/img/journal-posiciones.png) |
| **Resultado por activo** (modo oscuro) | **Bitácora con notas** |
| [![Activos](docs/img/journal-oscuro.png)](docs/img/journal-oscuro.png) | [![Bitácora](docs/img/journal-bitacora.png)](docs/img/journal-bitacora.png) |

**Órdenes abiertas e historial**: a qué distancia del precio está cada orden, cuánto moverían
y su comisión estimada; debajo, las ejecutadas y las canceladas.

[![Órdenes](docs/img/journal-ordenes.png)](docs/img/journal-ordenes.png)

<table>
<tr>
<td width="62%" valign="top">

**Gráfico de cada señal**, publicado como entidad `image` en Home Assistant: medias de 50 y
200 velas, máximo de 20 velas, stop y objetivos, volumen, RSI y MACD, con leyendas pensadas
para quien no es experto.

<img src="docs/img/signal-chart.png" alt="Gráfico de velas de una señal ENTRAR con indicadores" width="100%">

</td>
<td width="38%" valign="top">

**En el móvil**, la bitácora se adapta y respeta el tema claro u oscuro.

<img src="docs/img/journal-movil.png" alt="Bitácora OKX en un móvil, modo oscuro" width="100%">

</td>
</tr>
</table>

Cada señal también se explica en texto:

```text
SOL-USDC · ENTRAR · puntuación 85/100 · vela 2026-11-10 16:00 UTC
Motivos:
  +25  Tendencia: alcista, cierre 188,4 > EMA50 181,2 > EMA200 160,7
  +20  MACD: histograma pasa de -0,31 a 0,12
  +15  RSI(14): sube de 38 a 47 tras zona de retroceso
  + 0  Ruptura: cierre no supera el máximo de 20 velas (192,0)
  +10  Volumen: 1,8x la media de 20 velas (≥ 1,5x)
  +15  Fuerza relativa: +9,4 % vs BTC en 30 velas
Niveles: entrada 188,4 · stop 179,9 (2,0×ATR) · objetivos 201,1 / 213,9
```

## Cómo está hecho

```mermaid
flowchart LR
    OKX[(OKX API v5)]
    subgraph HA[Home Assistant OS]
        direction LR
        S[Señales cripto<br/>cada cierre de vela]
        I[Monitor intradía<br/>cada 5 min]
        J[Bitácora OKX<br/>cada 5 min · ingress]
        F[Análisis fundamental<br/>cada 5 min · ingress]
        C[Sentimiento Cripto<br/>cada fuente a su ritmo]
        M[(Mosquitto)]
        D[(MariaDB)]
        UI[Paneles, avisos<br/>y Telegram]
    end
    W[Esfera Wear OS<br/>complicaciones de HA]
    OKX -- velas públicas --> S & I & F
    APIs[(CoinGecko · DefiLlama<br/>GitHub)] --> F
    SAPIs[(alternative.me · RSS de medios<br/>CoinMarketCal · Forex Factory)] --> C
    OKX -- funding y long/short --> C
    OKX -- clave de solo lectura --> J
    S & I & J & C -- MQTT Discovery --> M --> UI
    J <--> D
    UI --> W
```

- **Núcleo puro y testeado.** Indicadores, reglas y cálculos de la bitácora son funciones sin
  red ni reloj. El backtest y las señales en vivo ejecutan exactamente el mismo código.
- **Validación honesta.** Walk-forward con costes, universo reconstruido vela a vela para no
  quedarse solo con las monedas que sobrevivieron, y 26 variantes documentadas
  ([research](docs/research/trials.md)).
- **Contabilidad como la de Hacienda.** FIFO con las comisiones dentro del coste. La
  rentabilidad es ponderada en el tiempo (TWR) para que una aportación no parezca ganancia.
- **Seguro por defecto.** Las señales no necesitan claves; la bitácora solo lee; operar exige
  confirmación en Telegram, stop-loss en el exchange y validación positiva.
- **Decisiones documentadas** en [ADRs](docs/adr/).

## Inicio rápido

Necesitas [uv](https://docs.astral.sh/uv/) y, para el stack completo, Docker.

```bash
uv sync                                    # dependencias
uv run ha-trading-helper scan              # ranking con motivos, sin Home Assistant
uv run python docs/demo/demo_journal.py .data/demo.db --serve   # bitácora de demo en :8099
make up                                    # Mosquitto + Home Assistant + apps en Docker
```

Para instalarlas en tu Home Assistant como apps locales:

```bash
make app-bundle    # una carpeta por app en dist/
```

Copia esas carpetas a `/addons/` y búscalas en *Ajustes → Apps → Tienda de apps*. El paso a
paso, las opciones y las entidades de cada app están en el **[manual de uso](docs/manual.md)**.

La esfera del reloj se compila con el Android SDK y se instala por ADB Wi-Fi
([guía](wear/README.md)):

```bash
make wear-install   # compila wear/ e instala la esfera en el reloj conectado con adb
```

## Calidad

| Aspecto | Cómo |
|---|---|
| Tests | unitarios, de propiedades (Hypothesis) e integración con Mosquitto y MariaDB reales en Docker |
| Cobertura | > 90 % en total y 100 % en indicadores y estrategia |
| Tipos y estilo | `mypy --strict`, Ruff |
| Seguridad | Bandit, pip-audit y escaneo de secretos |
| CI | GitHub Actions: lo anterior, las imágenes de las cinco apps para amd64 y arm64, y la esfera validada con el esquema oficial de Google y compilada |

```bash
make check    # lint + tipos + tests + auditoría
```

## Documentación

- [Manual de uso](docs/manual.md): instalación, opciones, entidades y uso de las apps.
- [Bitácora OKX](okx_journal/DOCS.md): requisitos, MariaDB y cómo calcula.
- [Análisis fundamental](crypto_fundamentals/DOCS.md): fuentes, claves gratuitas y cómo puntúa.
- [Avisos por Telegram](docs/telegram.md): el canal, el bot y qué envía cada app.
- [Apps de reloj](wear/README.md): la esfera, cómo instalarla y cómo añadir más apps de Wear OS.
- [Validación](docs/validation.md) e [investigación](docs/research/) de la estrategia.
- [Decisiones de diseño](docs/adr/).

## Contribuir

Es un proyecto personal que comparto como portfolio. Si encuentras un fallo o tienes una idea,
**abre un [issue](https://github.com/jmanera/ha-trading-helper/issues)**. No se aceptan pull
requests.

## Licencia

[MIT](LICENSE) © Juan Manera
