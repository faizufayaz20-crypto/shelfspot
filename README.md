# ShelfSpot

Find where a product sits inside a supermarket branch, with shelf details and walking directions from the entrance. Locations are entered manually by store staff. No beacons, GPS or hardware.

All supermarkets, branches and products in the demo data are fictional.

## Run locally (Windows, macOS or Linux)

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt -r requirements-dev.txt
copy .env.example .env          # macOS/Linux: cp .env.example .env
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000 for the customer page and http://127.0.0.1:8000/docs for the Swagger API docs. With no `DATABASE_URL`, a local SQLite file is created. Demo data loads on first start.

Run the tests with `pytest`.

## Deploy on Railway

1. Create a project. Add a **PostgreSQL** service.
2. Add a service from this GitHub repository.
3. On the app service, set variables: `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `ADMIN_TOKEN=<long random string>`, `SEED_DEMO=true`.
4. Generate a public domain on the app service. Health check: `/api/health`.

## Admin API (manual location mapping)

Send the header `X-Admin-Token: <ADMIN_TOKEN>`.

- `POST /api/admin/products` adds a product to a supermarket's catalogue.
- `PUT /api/admin/placements` sets or moves a product's shelf location in one branch. It uses a map point key such as `aisle-2`, plus rack, shelf and availability.

## Known limitations

This is a first version, not the full specification.

- **Not built yet:** JWT login and roles, a visual admin dashboard, floor-map editor, barcode scanner, bulk CSV import, shopping lists and route optimisation, QR codes, analytics, PWA and offline support, multiple floors, and the legal pages.
- Search matches words, not typos. Fuzzy matching is not implemented.
- The admin API is protected by one shared token, not per-user accounts.
- Each product has one location per branch.
- The demo has 16 products and one floor per branch.
- Availability is whatever staff last entered. It is not live inventory.
