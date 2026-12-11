"""Trading Bot panel, opened from Home Assistant's sidebar through ingress.

Buying takes two steps: *Revisar* holds a one-time token for the pair and amount, and
*Confirmar compra* spends it. Links and redirects use the ``X-Ingress-Path`` header.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from ha_trading_helper import __version__
from ha_trading_helper.bot.executor import OrderRejected
from ha_trading_helper.bot.params import QUOTE, BotParams
from ha_trading_helper.okx.client import OkxError

if TYPE_CHECKING:
    from ha_trading_helper.bot.service import BotService

TEMPLATES = Path(__file__).parent / "templates"
# Operaciones refreshes itself this often. Each refresh is 3 OKX requests (balance, algo
# orders, tickers), far below their limits (10, 20 and 20 per 2 s).
REFRESH_SECONDS = 60
PAIR = re.compile(r"^[A-Z0-9]{1,20}-EUR$")
FLAGS = (
    "use_ema",
    "use_rsi",
    "rsi_rising",
    "use_stoch",
    "stoch_k_above_d",
    "use_macd",
    "use_htf",
    "use_btc",
    "htf_rising",
    "use_volume",
)


def price(value: float | None) -> str:
    """Enough significant digits for anything from BTC to a meme coin, Spanish style."""
    if value is None:
        return "—"
    text = f"{value:,.2f}" if abs(value) >= 100 else f"{value:.6g}"
    return text.replace(",", "_").replace(".", ",").replace("_", ".")


def okx_url(pair: str) -> str:
    """OKX's spot trading page (chart included) for ``pair``, e.g. SOL-EUR."""
    return f"https://www.okx.com/trade-spot/{pair.lower()}"


def num(value: float | None, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:,.{digits}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def params_from_form(form: dict[str, Any]) -> BotParams:
    data: dict[str, Any] = {k: v for k, v in form.items() if k in BotParams.model_fields}
    for flag in FLAGS:
        data[flag] = flag in form
    for key, value in list(data.items()):
        if isinstance(value, str):
            data[key] = value.strip().replace(",", ".")
    return BotParams.model_validate(data)


def create_app(service: BotService, *, timezone: str = "Europe/Madrid") -> FastAPI:
    app = FastAPI(title="Trading Bot", docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(TEMPLATES))
    tz = ZoneInfo(timezone)

    def when(ts: datetime | None, pattern: str = "%d/%m/%Y %H:%M") -> str:
        return ts.astimezone(tz).strftime(pattern) if ts else "—"

    templates.env.filters.update(price=price, num=num, when=when, okx_url=okx_url)

    def render(request: Request, name: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        base = request.headers.get("X-Ingress-Path", "").rstrip("/")
        return templates.TemplateResponse(
            request,
            name,
            {
                "base": base,
                "version": __version__,
                "service": service,
                "p": service.params,
                "quote": QUOTE,
                "demo": service.demo,
                "can_trade": service.can_trade,
                "page": "senales",
                **ctx,
            },
            status_code=status,
        )

    @app.get("/", response_class=HTMLResponse)
    async def signals(request: Request) -> HTMLResponse:
        book, failed = None, False
        if service.params.max_positions > 0 and service.can_trade:
            try:
                book = await service.portfolio()
            except OkxError as exc:
                # Without the positions the amount and the limit are unknown: no amount.
                service.balance_error, failed = str(exc), True
        available = (
            None if failed else book.eur_available if book else await service.available_eur()
        )
        account = book.account_eur if book else None
        full = book is not None and book.open_positions >= service.params.max_positions
        return render(
            request,
            "signals.html",
            r=service.result,
            error=service.error,
            available=available,
            amount=(
                service.params.amount_for(available, account) if available is not None else None
            ),
            book=book,
            full=full,
            balance_error=service.balance_error,
        )

    @app.post("/analizar")
    async def analyze(request: Request) -> RedirectResponse:
        await service.run_scan()
        return _redirect(request, "")

    @app.post("/revisar", response_class=HTMLResponse)
    async def review(
        request: Request, pair: str = Form(...), amount: str = Form(...)
    ) -> HTMLResponse:
        try:
            value = float(amount.replace(",", "."))
        except ValueError:
            value = 0.0
        s = service.suggestion(pair) if PAIR.match(pair) else None
        problem = ""
        if s is None:
            problem = f"{pair[:24]} ya no está entre las sugerencias. Vuelve a analizar."
        elif value <= 0:
            problem = "El importe debe ser mayor que cero."
        elif 0 < service.params.max_amount < value:
            problem = (
                f"El importe supera el máximo por orden "
                f"({num(service.params.max_amount, 2)} {QUOTE})."
            )
        elif not service.can_trade:
            problem = "Faltan las claves de OKX en las opciones de la app: no puedo comprar."
        if problem:
            return render(request, "result.html", status=400, ok=False, message=problem)
        pending = service.prepare(pair, value)
        assert s is not None and pending is not None  # noqa: S101  # nosec B101 - checked above
        try:
            current = await service.current_price(pair)
        except OkxError:
            current = None
        return render(request, "confirm.html", s=s, pending=pending, current=current)

    @app.post("/confirmar", response_class=HTMLResponse)
    async def confirm(request: Request, token: str = Form(...)) -> HTMLResponse:
        try:
            trade = await service.confirm(token)
        except (OrderRejected, OkxError) as exc:
            return render(request, "result.html", status=400, ok=False, message=str(exc))
        return render(request, "result.html", ok=True, trade=trade, page="operaciones")

    @app.get("/parametros", response_class=HTMLResponse)
    def params_page(request: Request, guardado: int = 0) -> HTMLResponse:
        return render(request, "params.html", page="parametros", saved=bool(guardado), errors=[])

    @app.post("/parametros", response_class=HTMLResponse, response_model=None)
    async def save_params(request: Request) -> HTMLResponse | RedirectResponse:
        form = dict((await request.form()).items())
        try:
            params = params_from_form(form)
        except ValidationError as exc:
            errors = [
                f"{'.'.join(map(str, e['loc'])) or 'parámetros'}: {e['msg']}" for e in exc.errors()
            ]
            return render(
                request, "params.html", status=400, page="parametros", saved=False, errors=errors
            )
        service.update_params(params)
        return _redirect(request, "parametros?guardado=1")

    @app.post("/parametros/restablecer")
    def reset_params(request: Request) -> RedirectResponse:
        service.update_params(BotParams())
        return _redirect(request, "parametros?guardado=1")

    @app.get("/operaciones", response_class=HTMLResponse)
    async def trades(request: Request) -> HTMLResponse:
        book, problem = None, ""
        try:
            book = await service.portfolio()
        except OkxError as exc:
            problem = str(exc)
        return render(
            request,
            "trades.html",
            page="operaciones",
            book=book,
            problem=problem,
            now=datetime.now(UTC),
            refresh=REFRESH_SECONDS,
            trades=service.trade_log.all(),
        )

    @app.post("/operaciones/actualizar")
    async def refresh_trades(request: Request) -> RedirectResponse:
        if service.executor is not None:
            await service.executor.refresh_states()
        return _redirect(request, "operaciones")

    @app.get("/salud")
    def health() -> Response:
        return Response("ok", media_type="text/plain")

    return app


def _redirect(request: Request, path: str) -> RedirectResponse:
    base = request.headers.get("X-Ingress-Path", "").rstrip("/")
    return RedirectResponse(f"{base}/{path}", status_code=303)
