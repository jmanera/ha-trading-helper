# Avisos por Telegram

Todas las apps que avisan de algo lo envían directamente a un **canal de Telegram** (el del
proyecto se llama *JmaneraCriptoTradingBot*). Cada app llama a la API de Telegram con el token
y el chat id que pongas en sus opciones; no hace falta ninguna automatización de Home
Assistant para recibirlos. Si dejas esas opciones vacías, la app no envía nada por Telegram.

| App | Qué envía al canal |
|---|---|
| HA Trading Helper | Cada par que pasa a ENTRAR o SALIR, con su explicación; el gráfico si es la mejor oportunidad. Con `trading_enabled`, el aviso lleva el botón Comprar o Vender |
| Monitor intradía | Las alertas de cada ciclo de 5 min, juntas en un mensaje |
| Bitácora OKX | Las operaciones nuevas que trae cada sincronización (no la primera, que lee todo el histórico) |
| Trading Bot | Sugerencias nuevas tras cada análisis, compra ejecutada, TP o SL ejecutado en OKX y errores (análisis fallido u orden rechazada por OKX) |
| Análisis fundamental | Nada: no tiene avisos |

## Configuración

1. **Bot.** Usa el bot que ya tienes en Home Assistant o crea uno con
   [@BotFather](https://t.me/BotFather) (`/newbot`). Guarda el token.
2. **Canal.** En el canal, *Administradores → Añadir administrador* → el bot, con permiso para
   publicar mensajes. Sin ser administrador, Telegram rechaza los envíos
   («chat not found» o «not enough rights» en el registro de la app).
3. **Chat id del canal.** Un canal privado se identifica por un número que empieza por
   `-100`. La forma más sencilla: abre el canal en [Telegram Web](https://web.telegram.org/k/);
   la dirección termina en `#-1234567890`, y el chat id es `-1001234567890` (añade `100`
   detrás del signo menos). Si el canal fuera público, también vale `@nombre`.
4. En **cada app** (HA Trading Helper, Monitor intradía, Bitácora OKX y Trading Bot), en
   *Configuración*, rellena:
   - `telegram_bot_token`: el token del bot (se guarda como contraseña, no va al repositorio).
   - `telegram_chat_id`: el chat id del canal, p. ej. `-1001234567890`.

   Guarda y reinicia la app. Fuera de Home Assistant valen las variables de entorno
   `HTH_TELEGRAM_BOT_TOKEN` y `HTH_TELEGRAM_CHAT_ID` (o un `.env` que no se sube a git).

Si Telegram falla, la app lo apunta en su registro (sin el token) y sigue funcionando: un aviso
perdido nunca para un análisis, una sincronización ni una orden. Telegram limita la ráfaga de
mensajes a un canal; si responde «demasiadas peticiones», la app espera lo que indique (hasta
30 s) y lo reintenta una vez.

## Automatizaciones de ejemplo

Los avisos de `dashboards/automations/ha_trading_helper.yaml`,
`ha_trading_helper_telegram.yaml` (el primero, «aviso de ENTRAR / SALIR») e
`intraday_monitor.yaml` hacen lo mismo que el canal por otro camino. Si configuras el canal,
no los importes o recibirás cada aviso dos veces.

Para **operar** desde los botones del canal siguen haciendo falta las automatizaciones-puente
de `ha_trading_helper_telegram.yaml` (botón, texto y respuesta), con el mismo bot en Home
Assistant y en la app. La conversación (importe, Confirmar) continúa en tu chat privado con el
bot, porque en un canal no se puede responder al bot. Si al pulsar el botón no pasa nada, añade
el chat id del canal a los chats permitidos de la integración de Telegram en Home Assistant.
