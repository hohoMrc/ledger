"""seed categories, payment methods and seller-category map (spec §5.4, §5.5, §6)

Revision ID: a1c0seed0002
Revises: 75ea802bf943
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a1c0seed0002"
down_revision = "75ea802bf943"
branch_labels = None
depends_on = None

CATEGORIES = [
    # name, icon (text code), color
    ("餐飲", "food", "#E8B34B"),
    ("交通", "transit", "#5AA9E6"),
    ("購物", "shop", "#C084FC"),
    ("居家", "home", "#4CC38A"),
    ("醫療健康", "health", "#F26D6D"),
    ("娛樂", "fun", "#F59E6B"),
    ("育兒", "kids", "#F472B6"),
    ("訂閱服務", "sub", "#7DD3FC"),
    ("保險稅費", "tax", "#A3A3F5"),
    ("其他", "other", "#9AA3B2"),
]
PAYMENT_METHODS = ["現金", "國泰", "富邦", "台新", "永豐"]
# MCP seller.category codes seen in Phase 0 -> category name. `unknown` is deliberately
# absent: it falls through to the inbox (§6 rule 6). Editable later in settings.
SELLER_CATEGORY_MAP = {
    "restaurant": "餐飲",
    "transport": "交通",
    "home": "居家",
    "grocery": "購物",
    "entertainment": "娛樂",
}


def upgrade() -> None:
    categories = sa.table(
        "categories",
        sa.column("id", sa.Integer),
        sa.column("name", sa.String),
        sa.column("icon", sa.String),
        sa.column("color", sa.String),
        sa.column("sort_order", sa.Integer),
        sa.column("is_active", sa.Boolean),
    )
    op.bulk_insert(
        categories,
        [
            {"id": i + 1, "name": n, "icon": icon, "color": c, "sort_order": i + 1, "is_active": True}
            for i, (n, icon, c) in enumerate(CATEGORIES)
        ],
    )
    methods = sa.table(
        "payment_methods",
        sa.column("id", sa.Integer),
        sa.column("name", sa.String),
        sa.column("sort_order", sa.Integer),
        sa.column("is_active", sa.Boolean),
    )
    op.bulk_insert(
        methods,
        [{"id": i + 1, "name": n, "sort_order": i + 1, "is_active": True} for i, n in enumerate(PAYMENT_METHODS)],
    )
    ids = {n: i + 1 for i, (n, _, _) in enumerate(CATEGORIES)}
    mapping = sa.table("seller_category_map", sa.column("seller_category", sa.String), sa.column("category_id", sa.Integer))
    op.bulk_insert(mapping, [{"seller_category": k, "category_id": ids[v]} for k, v in SELLER_CATEGORY_MAP.items()])


def downgrade() -> None:
    op.execute("DELETE FROM seller_category_map")
    op.execute("DELETE FROM payment_methods")
    op.execute("DELETE FROM categories")
