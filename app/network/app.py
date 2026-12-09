from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.network.lifecycle import network_lifespan
from app.network.routes import install_internal_routes
from app.network.settings import load_network_settings


def create_app() -> FastAPI:
    from app.api.main import create_app as create_product_app

    settings = load_network_settings()
    app = create_product_app()
    product_lifespan = app.router.lifespan_context
    networking = network_lifespan(settings, app.state.session_factory)

    @asynccontextmanager
    async def combined(application):
        async with product_lifespan(application):
            async with networking(application):
                yield

    app.router.lifespan_context = combined
    install_internal_routes(app, lambda: app.state.fts_services)
    return app
