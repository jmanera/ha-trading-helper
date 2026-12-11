# ADR 0007: Avisos de todas las apps a un canal de Telegram

Fecha: 2026-12-11 · Estado: aceptada

## Contexto

Los avisos salían por automatizaciones de Home Assistant (ENTRAR/SALIR del Trading Helper y
alertas del Monitor intradía); la Bitácora y el Trading Bot no avisaban. Se pide que todas las
notificaciones lleguen a un canal de Telegram (*JmaneraCriptoTradingBot*).

## Decisiones

1. **Cada app envía directamente** con la API de Telegram (`publish/telegram.py`). El token y
   el chat id son opciones de cada app (`telegram_bot_token` como contraseña,
   `telegram_chat_id`); nunca van en el repositorio. Vacías = sin avisos.
2. **Revisa ADR 0002, decisión 2**: la app ahora sí conoce el token, pero solo para *enviar*
   (`sendMessage`, `sendPhoto`). Home Assistant sigue siendo el único que lee el bot
   (polling) y sigue llevando la conversación de compra y venta por MQTT, en el chat privado.
3. **Enviar nunca falla hacia fuera**: errores y respuestas no válidas se registran sin el
   token y se descartan. Ante un 429 se espera `retry_after` (máx. 30 s) y se reintenta una vez.
4. **Qué se avisa**: Trading Helper, cambios a ENTRAR o SALIR (con gráfico si es la mejor
   oportunidad y botón de operar si `trading_enabled`); Monitor intradía, las alertas de un
   ciclo en un solo mensaje; Bitácora, operaciones nuevas agrupadas por orden (no en la
   primera sincronización); Trading Bot, sugerencias nuevas respecto al análisis anterior,
   compra ejecutada, TP/SL ejecutado (OKX `actualSide`) y errores de análisis u órdenes
   rechazadas por OKX (un error repetido no se vuelve a avisar).

## Consecuencias

- Tras reiniciar el Trading Bot, el primer análisis avisa de todas sus sugerencias.
- El resultado de un TP/SL es aproximado: precio de disparo, sin comisiones ni deslizamiento.
- Las automatizaciones de ejemplo que avisaban quedan como alternativa; con el canal
  configurado duplican los avisos.
