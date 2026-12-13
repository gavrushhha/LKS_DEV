"""Защищённые маршруты документации stage на общей проверке личности."""

import json

from fastapi import APIRouter, Depends, FastAPI
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from starlette.responses import HTMLResponse, JSONResponse

from app.core.deps import require_roles


def _schema_script(app: FastAPI) -> str:
    # В HTML попадает только схема, а не Bearer. Не дать JSON закрыть script-тег.
    return (
        json.dumps(app.openapi(), ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def install_stage_documentation(app: FastAPI) -> None:
    """Подключить все URL документации только для разработчиков и тестировщиков."""
    router = APIRouter(dependencies=[Depends(require_roles("developer", "tester"))], include_in_schema=False)

    @router.get("/openapi.json")
    async def openapi_document() -> JSONResponse:
        """Получить защищённую схему приложения."""
        return JSONResponse(app.openapi(), headers={"Cache-Control": "no-store"})

    @router.get("/docs")
    async def swagger_document() -> HTMLResponse:
        """Получить защищённый интерфейс Swagger."""
        response = get_swagger_ui_html(
            openapi_url="/openapi.json", title=app.title, oauth2_redirect_url="/docs/oauth2-redirect"
        )
        document = (
            bytes(response.body).decode().replace("url: '/openapi.json',", f"spec: {_schema_script(app)},")
        )
        return HTMLResponse(document, headers={"Cache-Control": "no-store"})

    @router.get("/docs/oauth2-redirect")
    async def swagger_redirect() -> HTMLResponse:
        """Получить защищённую служебную страницу Swagger."""
        response = get_swagger_ui_oauth2_redirect_html()
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("/redoc")
    async def redoc_document() -> HTMLResponse:
        """Получить защищённый интерфейс ReDoc."""
        response = get_redoc_html(openapi_url="/openapi.json", title=app.title)
        document = (
            bytes(response.body)
            .decode()
            .replace('<redoc spec-url="/openapi.json"></redoc>', '<div id="redoc"></div>')
        )
        document = document.replace(
            "</body>",
            "<script>Redoc.init("
            + _schema_script(app)
            + ", {}, document.getElementById('redoc'));</script></body>",
        )
        return HTMLResponse(document, headers={"Cache-Control": "no-store"})

    app.include_router(router)
