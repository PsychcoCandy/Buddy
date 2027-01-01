import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

load_dotenv()
url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")

with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as conn:
    has_carts = conn.execute(
        "SELECT to_regclass('public.shopping_carts') IS NOT NULL"
    ).fetchone()[0]

    for number in ["001", "002", "003", "004", "005"]:
        if number == "002" and has_carts:
            print("002 skipped: cart tables already exist")
            continue
        path = next(Path("migrations").glob(f"{number}_*.sql"))
        conn.execute(path.read_text(encoding="utf-8-sig"))
        print(f"{path.name} done")