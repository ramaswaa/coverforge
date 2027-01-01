import argparse
import json
import logging
import os
import signal
import threading
from pathlib import Path

import psycopg
import yaml

from . import telemetry
from .api import create_app, publish_product
from .assessor import make_assessor
from .db import make_pool, migrate, tenant_tx
from .events import TYPES
from .product import ProductDefinition
from .settings import Settings
from .worker import Worker

ROOT = Path(os.environ.get("COVERFORGE_ROOT", Path(__file__).resolve().parents[2]))


def seed(owner_dsn: str, app_dsn: str, products: Path) -> None:
    pool = make_pool(app_dsn, 1)
    try:
        for folder in sorted(p for p in products.iterdir() if p.is_dir()):
            with psycopg.connect(owner_dsn) as conn:
                conn.execute("INSERT INTO tenants (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                             (folder.name, folder.name.replace("-", " ").title()))
            for path in sorted(folder.glob("*.yaml")):
                product = ProductDefinition.model_validate(yaml.safe_load(path.read_text()))
                with tenant_tx(pool, folder.name) as conn:
                    if not conn.execute("SELECT 1 FROM products WHERE product_id = %s", (product.product_id,)).fetchone():
                        publish_product(conn, folder.name, product, "seed")
    finally:
        pool.close()


def contracts() -> dict[str, str]:
    blank = Settings("", "", "", "", "", "simulated", "")
    docs = {"openapi.json": create_app(blank, None).openapi(),
            "events.json": {name: model.model_json_schema() for name, model in TYPES.items()}}
    return {name: json.dumps(doc, indent=2, sort_keys=True) + "\n" for name, doc in docs.items()}


def main() -> None:
    parser = argparse.ArgumentParser(prog="coverforge")
    parser.add_argument("command", choices=["migrate", "api", "worker", "contracts"])
    command = parser.parse_args().command
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if command == "contracts":
        for name, text in contracts().items():
            (ROOT / "contracts" / name).write_text(text)
        return
    if command == "migrate":
        owner = os.environ["COVERFORGE_OWNER_DSN"]
        migrate(owner, os.environ["COVERFORGE_APP_PASSWORD"], os.environ["COVERFORGE_WORKER_PASSWORD"],
                ROOT / "db" / "001_schema.sql")
        seed(owner, os.environ["COVERFORGE_APP_DSN"], ROOT / "products")
        return

    settings = Settings.from_env()
    telemetry.configure(f"coverforge-{command}")
    if command == "api":
        import uvicorn

        uvicorn.run(create_app(settings, make_pool(settings.app_dsn)), host=os.environ.get("HOST", "127.0.0.1"),
                    port=int(os.environ.get("PORT", "8020")))
        return
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    lease = float(os.environ.get("COVERFORGE_LEASE_SECONDS", "300"))
    assessor = make_assessor(settings.assessor, settings.model)
    Worker(make_pool(settings.worker_dsn, 2), assessor, lease).run_forever(stop)
