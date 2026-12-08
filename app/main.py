"""ShelfSpot API: supermarket branches, manual product placements and indoor routes."""

import heapq
import hmac
import math
import os
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import (DateTime, Float, ForeignKey, String, UniqueConstraint, create_engine,
                        func, or_, select)
from sqlalchemy.orm import (DeclarativeBase, Mapped, Session, joinedload, mapped_column,
                            relationship, sessionmaker)

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = os.getenv("DATABASE_URL", "") or f"sqlite:///{BASE_DIR / 'shelfspot.db'}"
if DATABASE_URL.startswith(("postgres://", "postgresql://")):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL.split("://", 1)[1]
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

AVAILABILITY = Literal["in_stock", "low_stock", "out_of_stock", "unknown"]
REPORT_KINDS = Literal["not_here", "wrong_aisle", "wrong_rack", "wrong_shelf",
                       "unavailable", "wrong_price", "wrong_details", "other"]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Supermarket(Base):
    __tablename__ = "supermarkets"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))


class Branch(Base):
    __tablename__ = "branches"
    id: Mapped[int] = mapped_column(primary_key=True)
    supermarket_id: Mapped[int] = mapped_column(ForeignKey("supermarkets.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    city: Mapped[str] = mapped_column(String(120))
    hours: Mapped[str] = mapped_column(String(120), default="9:00 AM - 10:00 PM")
    supermarket: Mapped[Supermarket] = relationship()


class Product(Base):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    supermarket_id: Mapped[int] = mapped_column(ForeignKey("supermarkets.id"), index=True)
    name: Mapped[str] = mapped_column(String(160), index=True)
    brand: Mapped[str] = mapped_column(String(80), index=True)
    category: Mapped[str] = mapped_column(String(80), index=True)
    barcode: Mapped[str] = mapped_column(String(32), index=True, default="")
    price: Mapped[float] = mapped_column(Float, default=0)


class MapNode(Base):
    """A point on a branch's walkable navigation graph (entrance, junction, aisle, billing)."""
    __tablename__ = "map_nodes"
    __table_args__ = (UniqueConstraint("branch_id", "key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id"), index=True)
    key: Mapped[str] = mapped_column(String(40))
    label: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(20))
    x: Mapped[float] = mapped_column(Float)
    y: Mapped[float] = mapped_column(Float)


class MapEdge(Base):
    """A walkable connection between two nodes. Shelves are never edges."""
    __tablename__ = "map_edges"
    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id"), index=True)
    a_id: Mapped[int] = mapped_column(ForeignKey("map_nodes.id"))
    b_id: Mapped[int] = mapped_column(ForeignKey("map_nodes.id"))
    weight: Mapped[float] = mapped_column(Float)


class Placement(Base):
    """Where a product sits inside one branch. One placement per product per branch."""
    __tablename__ = "placements"
    __table_args__ = (UniqueConstraint("branch_id", "product_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    node_id: Mapped[int] = mapped_column(ForeignKey("map_nodes.id"))
    floor: Mapped[str] = mapped_column(String(20), default="Ground floor")
    aisle: Mapped[str] = mapped_column(String(20))
    rack: Mapped[str] = mapped_column(String(20))
    shelf: Mapped[str] = mapped_column(String(20))
    position: Mapped[str] = mapped_column(String(60), default="")
    availability: Mapped[str] = mapped_column(String(20), default="unknown")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    product: Mapped[Product] = relationship()
    node: Mapped[MapNode] = relationship()
    branch: Mapped[Branch] = relationship()


class Report(Base):
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    placement_id: Mapped[int] = mapped_column(ForeignKey("placements.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    note: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlacementIn(BaseModel):
    branch_id: int
    product_id: int
    node_key: str = Field(max_length=40)
    floor: str = Field(default="Ground floor", max_length=20)
    rack: str = Field(max_length=20)
    shelf: str = Field(max_length=20)
    position: str = Field(default="", max_length=60)
    availability: AVAILABILITY = "unknown"


class ProductIn(BaseModel):
    supermarket_id: int
    name: str = Field(min_length=2, max_length=160)
    brand: str = Field(default="", max_length=80)
    category: str = Field(min_length=2, max_length=80)
    barcode: str = Field(default="", max_length=32)
    price: float = Field(default=0, ge=0)


class ReportIn(BaseModel):
    placement_id: int
    kind: REPORT_KINDS
    note: str = Field(default="", max_length=500)


def shortest_path(edges: list[tuple[int, int, float]], start: int, goal: int) -> list[int] | None:
    """Dijkstra over an undirected weighted graph. Returns node ids from start to goal, or None."""
    adj: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for a, b, w in edges:
        adj[a].append((b, w))
        adj[b].append((a, w))
    dist = {start: 0.0}
    prev: dict[int, int] = {}
    heap = [(0.0, start)]
    while heap:
        d, node = heapq.heappop(heap)
        if node == goal:
            break
        if d > dist.get(node, math.inf):
            continue
        for nxt, w in adj[node]:
            nd = d + w
            if nd < dist.get(nxt, math.inf):
                dist[nxt] = nd
                prev[nxt] = node
                heapq.heappush(heap, (nd, nxt))
    if goal not in dist:
        return None
    path = [goal]
    while path[-1] != start:
        path.append(prev[path[-1]])
    return path[::-1]


# Fictional demo layout. Coordinates are on a 520 x 420 SVG canvas.
MAP_NODES = [
    ("entrance", "Entrance", "entrance", 60, 300),
    ("hall", "Central hall", "junction", 170, 300),
    ("aisle-1", "Aisle 1", "aisle", 280, 120),
    ("aisle-2", "Aisle 2", "aisle", 280, 300),
    ("aisle-3", "Aisle 3", "aisle", 280, 480),
    ("billing", "Billing counters", "billing", 440, 300),
]
MAP_LINKS = [("entrance", "hall"), ("hall", "aisle-1"), ("hall", "aisle-2"),
             ("hall", "aisle-3"), ("hall", "billing")]
AISLE_ORDER = ["aisle-1", "aisle-2", "aisle-3"]
CATEGORY_AISLE = {"Rice and grains": "aisle-1", "Dairy": "aisle-1", "Snacks": "aisle-2",
                  "Beverages": "aisle-2", "Bakery": "aisle-2", "Personal care": "aisle-3",
                  "Household cleaning": "aisle-3", "Baby care": "aisle-3"}
CATALOGUE = [
    ("Basmati Rice 5 kg", "India Gate", "Rice and grains", 640),
    ("Toor Dal 1 kg", "Tata Sampann", "Rice and grains", 190),
    ("Whole Wheat Atta 5 kg", "Aashirvaad", "Rice and grains", 295),
    ("Instant Noodles Masala 70 g", "Maggi", "Snacks", 14),
    ("Salted Potato Chips 52 g", "Lays", "Snacks", 20),
    ("Digestive Biscuits 250 g", "Britannia", "Snacks", 45),
    ("Orange Juice 1 L", "Tropicana", "Beverages", 120),
    ("Cola 750 ml", "Coca-Cola", "Beverages", 70),
    ("Green Tea 25 bags", "Tata Tea", "Beverages", 180),
    ("Toothpaste Herbal 150 g", "Colgate", "Personal care", 110),
    ("Shampoo Anti-Dandruff 340 ml", "Head & Shoulders", "Personal care", 299),
    ("Bath Soap Sandal 125 g", "Mysore Sandal", "Personal care", 65),
    ("Dishwash Liquid 500 ml", "Vim", "Household cleaning", 145),
    ("Floor Cleaner 1 L", "Lizol", "Household cleaning", 210),
    ("Fresh Milk 1 L", "Amul", "Dairy", 68),
    ("Baby Diapers Medium", "Pampers", "Baby care", 799),
]
DEMO_SUPERMARKETS = [
    ("Demo FreshMart", [("Anantapur Main Branch", "Anantapur"), ("Kadapa Central", "Kadapa")]),
    ("Demo Green Basket", [("Anantapur Market", "Anantapur"), ("Kurnool Town", "Kurnool")]),
]


def seed(db: Session) -> None:
    """Load fictional demo data once, when the database is empty."""
    if db.scalar(select(func.count(Supermarket.id))):
        return
    for s_index, (sname, branches) in enumerate(DEMO_SUPERMARKETS):
        sm = Supermarket(name=sname)
        db.add(sm)
        db.flush()
        products = []
        for i, (name, brand, cat, price) in enumerate(CATALOGUE):
            p = Product(supermarket_id=sm.id, name=name, brand=brand, category=cat,
                        barcode=f"8901{s_index}{i:08d}", price=price)
            db.add(p)
            products.append(p)
        db.flush()
        for b_index, (bname, city) in enumerate(branches):
            br = Branch(supermarket_id=sm.id, name=bname, city=city)
            db.add(br)
            db.flush()
            nodes = {}
            for key, label, kind, x, y in MAP_NODES:
                node = MapNode(branch_id=br.id, key=key, label=label, kind=kind, x=x, y=y)
                db.add(node)
                nodes[key] = node
            db.flush()
            for a, b in MAP_LINKS:
                na, nb = nodes[a], nodes[b]
                db.add(MapEdge(branch_id=br.id, a_id=na.id, b_id=nb.id,
                               weight=math.dist((na.x, na.y), (nb.x, nb.y))))
            offset = s_index + b_index  # each branch shelves products differently
            for p in products:
                base = AISLE_ORDER.index(CATEGORY_AISLE[p.category])
                key = AISLE_ORDER[(base + offset) % len(AISLE_ORDER)]
                db.add(Placement(
                    branch_id=br.id, product_id=p.id, node_id=nodes[key].id,
                    aisle=key.split("-")[1], rack=str(1 + p.id % 3), shelf=str(1 + p.id % 4),
                    position="Left side", availability=["in_stock", "low_stock", "in_stock", "unknown"][p.id % 4],
                ))
    db.commit()


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(engine)
    if os.getenv("SEED_DEMO", "true").lower() == "true":
        with SessionLocal() as db:
            seed(db)
    yield


app = FastAPI(title="ShelfSpot API", version="0.1.0", lifespan=lifespan)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
    if not ADMIN_TOKEN or not hmac.compare_digest(x_admin_token or "", ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="Admin token is missing or invalid.")


def get_or_404(db: Session, model, obj_id: int, label: str):
    obj = db.get(model, obj_id)
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{label} not found.")
    return obj


def placement_out(p: Placement) -> dict:
    return {
        "placement_id": p.id, "product_id": p.product_id, "name": p.product.name,
        "brand": p.product.brand, "category": p.product.category, "barcode": p.product.barcode,
        "price": p.product.price, "branch_id": p.branch_id, "branch": p.branch.name,
        "supermarket": p.branch.supermarket.name, "floor": p.floor, "aisle": p.aisle,
        "rack": p.rack, "shelf": p.shelf, "position": p.position,
        "availability": p.availability, "node_key": p.node.key,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


def directions(path: list[MapNode], p: Placement) -> list[str]:
    steps = [f"Start at {path[0].label}."]
    steps += [f"Walk to {n.label}." for n in path[1:]]
    steps.append(f"Find aisle {p.aisle}, rack {p.rack}, shelf {p.shelf}"
                 f"{', ' + p.position.lower() if p.position else ''}. Look for {p.product.name}.")
    return steps


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/branches")
def list_branches(db: Session = Depends(get_db)):
    rows = db.scalars(select(Branch).options(joinedload(Branch.supermarket))
                      .order_by(Branch.supermarket_id, Branch.id)).all()
    return [{"id": b.id, "name": b.name, "city": b.city, "hours": b.hours,
             "supermarket": b.supermarket.name, "supermarket_id": b.supermarket_id} for b in rows]


@app.get("/api/search")
def search(q: str = Query("", max_length=80), branch_id: int | None = None,
           limit: int = Query(40, ge=1, le=100), db: Session = Depends(get_db)):
    """Every word in q must match the product name, brand, category or barcode."""
    stmt = (select(Placement).join(Placement.product)
            .options(joinedload(Placement.product), joinedload(Placement.node),
                     joinedload(Placement.branch).joinedload(Branch.supermarket)))
    if branch_id:
        stmt = stmt.where(Placement.branch_id == branch_id)
    for token in q.split():
        pattern = f"%{token}%"
        stmt = stmt.where(or_(Product.name.ilike(pattern), Product.brand.ilike(pattern),
                              Product.category.ilike(pattern), Product.barcode == token))
    stmt = stmt.order_by(Product.name).limit(limit)
    return [placement_out(p) for p in db.scalars(stmt).unique().all()]


@app.get("/api/branches/{branch_id}/map")
def branch_map(branch_id: int, db: Session = Depends(get_db)):
    branch = get_or_404(db, Branch, branch_id, "Branch")
    nodes = db.scalars(select(MapNode).where(MapNode.branch_id == branch_id)).all()
    edges = db.scalars(select(MapEdge).where(MapEdge.branch_id == branch_id)).all()
    return {
        "branch": branch.name,
        "nodes": [{"id": n.id, "key": n.key, "label": n.label, "kind": n.kind, "x": n.x, "y": n.y}
                  for n in nodes],
        "edges": [{"a": e.a_id, "b": e.b_id} for e in edges],
    }


@app.get("/api/branches/{branch_id}/route")
def route(branch_id: int, placement_id: int, start: str = Query("entrance", max_length=40),
          db: Session = Depends(get_db)):
    placement = get_or_404(db, Placement, placement_id, "Placement")
    if placement.branch_id != branch_id:
        raise HTTPException(status_code=404, detail="Placement not found in this branch.")
    nodes = {n.key: n for n in db.scalars(select(MapNode).where(MapNode.branch_id == branch_id))}
    if start not in nodes:
        raise HTTPException(status_code=404, detail=f"Start point '{start}' is not on this map.")
    by_id = {n.id: n for n in nodes.values()}
    edges = [(e.a_id, e.b_id, e.weight)
             for e in db.scalars(select(MapEdge).where(MapEdge.branch_id == branch_id))]
    path_ids = shortest_path(edges, nodes[start].id, placement.node_id)
    if path_ids is None:
        raise HTTPException(status_code=422, detail="This location cannot be reached from the selected start point.")
    path = [by_id[i] for i in path_ids]
    return {
        "placement": placement_out(placement),
        "path": [{"id": n.id, "key": n.key, "label": n.label, "x": n.x, "y": n.y} for n in path],
        "steps": directions(path, placement),
        "note": "Directions start from the selected point. ShelfSpot does not track your live position.",
    }


@app.post("/api/reports", status_code=201)
def create_report(body: ReportIn, db: Session = Depends(get_db)):
    get_or_404(db, Placement, body.placement_id, "Placement")
    db.add(Report(placement_id=body.placement_id, kind=body.kind, note=body.note))
    db.commit()
    return {"status": "received",
            "message": "Thanks. A store employee will verify this before the location changes."}


@app.post("/api/admin/products", status_code=201, dependencies=[Depends(require_admin)])
def create_product(body: ProductIn, db: Session = Depends(get_db)):
    get_or_404(db, Supermarket, body.supermarket_id, "Supermarket")
    p = Product(**body.model_dump())
    db.add(p)
    db.commit()
    return {"id": p.id, "name": p.name}


@app.put("/api/admin/placements", dependencies=[Depends(require_admin)])
def upsert_placement(body: PlacementIn, db: Session = Depends(get_db)):
    """Create or move a product's shelf location in one branch. Scoped to that branch's supermarket."""
    branch = get_or_404(db, Branch, body.branch_id, "Branch")
    product = get_or_404(db, Product, body.product_id, "Product")
    if product.supermarket_id != branch.supermarket_id:
        raise HTTPException(status_code=422, detail="Product belongs to a different supermarket.")
    node = db.scalar(select(MapNode).where(MapNode.branch_id == branch.id,
                                           MapNode.key == body.node_key))
    if node is None:
        raise HTTPException(status_code=422, detail=f"No map point '{body.node_key}' in this branch.")
    placement = db.scalar(select(Placement).where(Placement.branch_id == branch.id,
                                                  Placement.product_id == product.id))
    placement = placement or Placement(branch_id=branch.id, product_id=product.id)
    placement.node_id = node.id
    placement.floor = body.floor
    placement.aisle = node.key.split("-")[-1] if node.kind == "aisle" else node.label
    placement.rack = body.rack
    placement.shelf = body.shelf
    placement.position = body.position
    placement.availability = body.availability
    db.add(placement)
    db.commit()
    return {"placement_id": placement.id, "status": "saved"}


app.mount("/", StaticFiles(directory=BASE_DIR / "static", html=True), name="static")
