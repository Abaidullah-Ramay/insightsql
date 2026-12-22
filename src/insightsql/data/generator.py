"""Deterministic synthetic commerce dataset for the fictional retailer "Harborline Goods".

Everything here is invented. Identifiers, names, e-mail addresses (``@example.test``) and phone numbers (``555-01xx``)
are fictional; payment tokens are random strings with a ``tok_test_`` prefix.

Design notes
------------
* A single ``random.Random(seed)`` drives generation in a fixed order, so the same seed yields byte-identical rows.
  ``dataset_sha256`` fingerprints the canonical rows and is checked against the committed manifest at seed time.
* Money is generated in integer cents and only converted to ``Decimal`` at the end, avoiding float drift.
* Deliberate realism/traps for evaluation: NULL regions and discounts, partial refunds, lines refunded twice (a
  join-fan-out trap), repeat buyers (skewed customer weights), premium outlier prices, cancelled/pending orders that
  must be excluded from revenue, and seasonality.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from insightsql.config import DATA_COVERAGE_END_EXCLUSIVE, DATA_COVERAGE_START

DATASET_VERSION = "harborline-commerce-v1"
DEFAULT_SEED = 20260701

N_CUSTOMERS = 500
N_ORDERS = 3000

REGIONS: list[tuple[int, str]] = [
    (1, "Northeast"),
    (2, "Southeast"),
    (3, "Midwest"),
    (4, "Southwest"),
    (5, "West"),
    (6, "Pacific Northwest"),
]

# category -> (product name stems, typical price range in cents, relative demand weight)
CATEGORIES: dict[str, tuple[list[str], tuple[int, int], float]] = {
    "Apparel": (
        [
            "Harbor Fleece Hoodie",
            "Tidewater Rain Shell",
            "Breakwater Chino",
            "Saltmarsh Flannel Shirt",
            "Driftwood Knit Beanie",
            "Lighthouse Crew Tee",
            "Coastline Puffer Vest",
            "Sandbar Linen Shirt",
            "Anchor Wool Socks",
            "Gale Softshell Jacket",
        ],
        (1800, 18900),
        1.4,
    ),
    "Footwear": (
        [
            "Dockside Leather Loafer",
            "Trailmark Hiking Boot",
            "Shoreline Canvas Sneaker",
            "Quayside Rain Boot",
            "Pier Runner Trainer",
            "Kelp Slip-On",
            "Tidepool Water Shoe",
            "Cobble Chelsea Boot",
            "Marina Sandal",
            "Ridgeback Trail Runner",
        ],
        (3900, 21900),
        1.0,
    ),
    "Outdoor": (
        [
            "Summit 2P Tent",
            "Cascade Sleeping Bag",
            "Ember Camp Stove",
            "Ridge Trekking Poles",
            "Northstar Headlamp",
            "Basin 40L Pack",
            "Current Dry Bag",
            "Granite Camp Chair",
            "Torrent Water Filter",
            "Aurora Lantern",
        ],
        (2400, 42900),
        1.1,
    ),
    "Home & Kitchen": (
        [
            "Copperline Espresso Machine",
            "Seastone Dinnerware Set",
            "Galley Chef Knife",
            "Harbor Linen Duvet",
            "Ferry Pour-Over Kettle",
            "Buoy Ceramic Mug Set",
            "Wharf Cast Iron Skillet",
            "Estuary Throw Blanket",
            "Port Glass Carafe",
            "Cove Bamboo Cutting Board",
        ],
        (1500, 32900),
        1.2,
    ),
    "Electronics": (
        [
            "Summit Pro Drone",
            "Beacon Wireless Earbuds",
            "Signal Bluetooth Speaker",
            "Compass Smartwatch",
            "Pulse Fitness Band",
            "Harbor Power Bank",
            "Echo Noise-Cancel Headphones",
            "Lumen E-Reader",
            "Tracker GPS Tag",
            "Nimbus Action Camera",
        ],
        (2900, 39900),
        0.9,
    ),
    "Beauty": (
        [
            "Sea Salt Body Scrub",
            "Kelp Face Serum",
            "Driftwood Beard Oil",
            "Tide Mineral Sunscreen",
            "Marine Clay Mask",
            "Coastal Lip Balm Trio",
            "Mist Hydrating Toner",
            "Shell Hand Cream",
            "Breeze Eau de Toilette",
            "Coral Night Cream",
        ],
        (900, 8900),
        1.0,
    ),
    "Books": (
        [
            "Field Guide to Coastal Birds",
            "The Lighthouse Keeper's Almanac",
            "Knots and Rigging Handbook",
            "Tidal Cooking",
            "Small Boat Navigation",
            "Atlas of Quiet Harbors",
            "The Fogbound Mystery",
            "Saltwater Gardening",
            "Maps of Imaginary Shores",
            "Stargazing at Sea",
        ],
        (1200, 4500),
        0.8,
    ),
    "Pet Supplies": (
        [
            "Harbor Dog Harness",
            "Buoyant Fetch Toy",
            "Seaside Cat Tree",
            "Driftwood Pet Bed",
            "Dockhand Leash",
            "Gull Feather Wand",
            "Tidy Paws Grooming Kit",
            "Captain's Pet Bowl Set",
            "Life Vest for Dogs",
            "Kelp Chew Treats",
        ],
        (800, 15900),
        0.9,
    ),
}

# Premium outliers keep "max price" and revenue-concentration questions interesting.
OUTLIER_PRICES_CENTS = {"Summit Pro Drone": 249_900, "Copperline Espresso Machine": 129_900}

CHANNELS = [("web", 0.55), ("mobile_app", 0.30), ("marketplace", 0.15)]
REFUND_REASONS = ["damaged", "wrong_size", "late_delivery", "not_as_described", "changed_mind"]

FIRST_NAMES = [
    "Avery",
    "Blake",
    "Casey",
    "Dana",
    "Emery",
    "Finley",
    "Harper",
    "Indy",
    "Jules",
    "Kai",
    "Logan",
    "Morgan",
    "Noor",
    "Oakley",
    "Parker",
    "Quinn",
    "Reese",
    "Sage",
    "Tatum",
    "Wren",
]
LAST_NAMES = [
    "Alder",
    "Brook",
    "Cove",
    "Dune",
    "Eddy",
    "Fjord",
    "Glen",
    "Haven",
    "Inlet",
    "Jetty",
    "Kestrel",
    "Lagoon",
    "Moor",
    "North",
    "Orca",
    "Piers",
    "Reed",
    "Shoal",
    "Tern",
    "Vale",
]


@dataclass(frozen=True)
class Dataset:
    """All generated rows, in load order, plus provenance."""

    seed: int
    regions: list[dict[str, Any]] = field(default_factory=list)
    customers: list[dict[str, Any]] = field(default_factory=list)
    products: list[dict[str, Any]] = field(default_factory=list)
    orders: list[dict[str, Any]] = field(default_factory=list)
    order_items: list[dict[str, Any]] = field(default_factory=list)
    refunds: list[dict[str, Any]] = field(default_factory=list)
    payment_tokens: list[dict[str, Any]] = field(default_factory=list)

    def tables(self) -> dict[str, list[dict[str, Any]]]:
        """Table name -> rows, in foreign-key-safe load order."""
        return {
            "commerce.regions": self.regions,
            "commerce.customers": self.customers,
            "commerce.products": self.products,
            "commerce.orders": self.orders,
            "commerce.order_items": self.order_items,
            "commerce.refunds": self.refunds,
            "restricted.payment_tokens": self.payment_tokens,
        }

    def row_counts(self) -> dict[str, int]:
        return {name: len(rows) for name, rows in self.tables().items()}


def _cents(value: int) -> Decimal:
    return (Decimal(value) / 100).quantize(Decimal("0.01"))


def _random_day(rng: random.Random, start: date, end_exclusive: date) -> date:
    return start + timedelta(days=rng.randrange((end_exclusive - start).days))


def _order_day_weights() -> tuple[list[date], list[float]]:
    """Daily order weights: gentle growth trend plus a November–December holiday peak and a summer lift."""
    days: list[date] = []
    weights: list[float] = []
    day = DATA_COVERAGE_START
    total_days = (DATA_COVERAGE_END_EXCLUSIVE - DATA_COVERAGE_START).days
    while day < DATA_COVERAGE_END_EXCLUSIVE:
        progress = (day - DATA_COVERAGE_START).days / total_days
        seasonal = {11: 1.6, 12: 1.9, 6: 1.15, 7: 1.15, 1: 0.8, 2: 0.8}.get(day.month, 1.0)
        days.append(day)
        weights.append((0.8 + 0.5 * progress) * seasonal)
        day += timedelta(days=1)
    return days, weights


def generate_dataset(seed: int = DEFAULT_SEED) -> Dataset:
    """Generate the full dataset deterministically from ``seed``."""
    rng = random.Random(seed)
    ds = Dataset(seed=seed)

    ds.regions.extend({"region_id": rid, "name": name} for rid, name in REGIONS)

    # --- Customers ----------------------------------------------------------------------------------------------
    for i in range(1, N_CUSTOMERS + 1):
        region_id = None if rng.random() < 0.03 else rng.choice(REGIONS)[0]
        ds.customers.append(
            {
                "customer_id": f"CUS-{i:05d}",
                "full_name": f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}",
                "email": f"customer{i:05d}@example.test",
                "phone": f"555-01{rng.randrange(100):02d}",
                "region_id": region_id,
                "segment": "small_business" if rng.random() < 0.2 else "consumer",
                "signup_date": _random_day(rng, date(2024, 6, 1), date(2026, 6, 15)),
            }
        )
        ds.payment_tokens.append(
            {
                "customer_id": f"CUS-{i:05d}",
                "card_brand": rng.choice(["visa", "mastercard", "amex"]),
                "card_last4": f"{rng.randrange(10_000):04d}",
                "token": f"tok_test_{rng.getrandbits(48):012x}",
            }
        )

    # --- Products -----------------------------------------------------------------------------------------------
    product_weights: list[float] = []
    pid = 0
    for category, (names, (lo, hi), demand) in CATEGORIES.items():
        for name in names:
            pid += 1
            price = OUTLIER_PRICES_CENTS.get(name, rng.randrange(lo, hi) // 100 * 100 + 99)
            ds.products.append(
                {
                    "product_id": f"PRD-{pid:03d}",
                    "name": name,
                    "category": category,
                    "list_price": _cents(price),
                    "launched_on": _random_day(rng, date(2023, 1, 1), date(2026, 3, 1)),
                }
            )
            # Expensive products sell less often.
            product_weights.append(demand / (1 + price / 20_000))

    # --- Orders -------------------------------------------------------------------------------------------------
    days, day_weights = _order_day_weights()
    order_days = sorted(rng.choices(days, weights=day_weights, k=N_ORDERS))
    # Skewed customer affinity creates a realistic population of repeat buyers.
    affinity = [min(rng.paretovariate(2.0), 6.0) for _ in ds.customers]
    channel_names = [c for c, _ in CHANNELS]
    channel_weights = [w for _, w in CHANNELS]
    refund_cutoff = datetime.combine(DATA_COVERAGE_END_EXCLUSIVE, datetime.min.time())

    product_indices = list(range(len(ds.products)))
    item_seq = 0
    refund_seq = 0
    for n, day in enumerate(order_days, start=1):
        eligible = [i for i, c in enumerate(ds.customers) if c["signup_date"] <= day]
        cust_idx = rng.choices(eligible, weights=[affinity[i] for i in eligible], k=1)[0]
        ordered_at = datetime.combine(day, datetime.min.time()) + timedelta(seconds=rng.randrange(6 * 3600, 23 * 3600))
        if day >= date(2026, 6, 16) and rng.random() < 0.4:
            status = "pending"
        elif rng.random() < 0.06:
            status = "cancelled"
        else:
            status = "completed"
        order_id = f"ORD-{n:06d}"
        ds.orders.append(
            {
                "order_id": order_id,
                "customer_id": ds.customers[cust_idx]["customer_id"],
                "ordered_at": ordered_at,
                "status": status,
                "channel": rng.choices(channel_names, weights=channel_weights, k=1)[0],
            }
        )

        n_items = rng.choices([1, 2, 3, 4], weights=[0.5, 0.3, 0.15, 0.05], k=1)[0]
        chosen: list[int] = []
        while len(chosen) < n_items:  # distinct products per order, weighted by demand
            idx = rng.choices(product_indices, weights=product_weights, k=1)[0]
            if idx not in chosen:
                chosen.append(idx)
        for prod_idx in chosen:
            product = ds.products[prod_idx]
            item_seq += 1
            list_cents = int(product["list_price"] * 100)
            # Occasional promotional price variance around list price.
            unit_cents = list_cents if rng.random() < 0.85 else int(list_cents * rng.uniform(0.75, 0.95))
            quantity = rng.choices([1, 2, 3], weights=[0.8, 0.15, 0.05], k=1)[0]
            line_cents = unit_cents * quantity
            discount_cents = None if rng.random() < 0.7 else int(line_cents * rng.uniform(0.05, 0.2))
            item_id = f"ITM-{item_seq:06d}"
            ds.order_items.append(
                {
                    "order_item_id": item_id,
                    "order_id": order_id,
                    "product_id": product["product_id"],
                    "quantity": quantity,
                    "unit_price": _cents(unit_cents),
                    "discount_amount": None if discount_cents is None else _cents(discount_cents),
                }
            )

            if status != "completed" or rng.random() >= 0.07:
                continue
            net_cents = line_cents - (discount_cents or 0)
            refund_total = net_cents if rng.random() < 0.45 else int(net_cents * rng.uniform(0.2, 0.9))
            # ~15% of refunded lines are refunded in two instalments: a naive join fans out line revenue.
            parts = [refund_total] if rng.random() >= 0.15 else [refund_total // 2, refund_total - refund_total // 2]
            refunded_at = ordered_at
            for part in parts:
                refunded_at = refunded_at + timedelta(days=rng.randrange(2, 30), seconds=rng.randrange(3600))
                if refunded_at >= refund_cutoff or part <= 0:
                    continue
                refund_seq += 1
                ds.refunds.append(
                    {
                        "refund_id": f"REF-{refund_seq:05d}",
                        "order_item_id": item_id,
                        "refunded_at": refunded_at,
                        "amount": _cents(part),
                        "reason": rng.choice(REFUND_REASONS),
                    }
                )
    return ds


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def dataset_sha256(ds: Dataset) -> str:
    """Stable fingerprint over all rows in load order."""
    digest = hashlib.sha256()
    for name, rows in ds.tables().items():
        digest.update(name.encode())
        for row in rows:
            digest.update(json.dumps({k: _canonical(v) for k, v in row.items()}, sort_keys=True).encode())
    return digest.hexdigest()


def build_manifest(ds: Dataset) -> dict[str, Any]:
    """Provenance record committed as ``data/fixtures/dataset_manifest.json``."""
    return {
        "dataset_version": DATASET_VERSION,
        "seed": ds.seed,
        "scenario_reference_date": DATA_COVERAGE_END_EXCLUSIVE.isoformat(),
        "coverage": {
            "start": DATA_COVERAGE_START.isoformat(),
            "end_exclusive": DATA_COVERAGE_END_EXCLUSIVE.isoformat(),
        },
        "row_counts": ds.row_counts(),
        "sha256": dataset_sha256(ds),
        "generator": "insightsql.data.generator.generate_dataset",
        "notes": "Fictional data. See docs/DATA_AND_EVAL.md for generating assumptions and known synthetic bias.",
    }


def manifest_json(ds: Dataset) -> str:
    return json.dumps(build_manifest(ds), indent=2, sort_keys=True) + "\n"


__all__ = [
    "DATASET_VERSION",
    "DEFAULT_SEED",
    "Dataset",
    "build_manifest",
    "dataset_sha256",
    "generate_dataset",
    "manifest_json",
]
