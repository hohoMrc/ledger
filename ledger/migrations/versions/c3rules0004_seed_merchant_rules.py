"""seed merchant / item rules; sync_runs.categorised_count

Fix spec L2 (2026-12-19): 327 invoices were uncategorised because every one of them had
MCP seller.category 'unknown' and no store rules existed. Rules come from the actual
uncategorised store distribution (HOHO approved the mapping) plus common chains.
Existing rules with the same (match_type, pattern) are left as they are.

Revision ID: c3rules0004
Revises: b2phase20003
"""

from __future__ import annotations

import time

import sqlalchemy as sa
from alembic import op

revision = "c3rules0004"
down_revision = "b2phase20003"
branch_labels = None
depends_on = None

SEED_PRIORITY = -10  # below rules the owner creates ("記住這家店" uses 0)

MERCHANT_RULES: dict[str, list[str]] = {
    "交通": ["睿太數位", "竑穗興業", "台灣中油", "台塑石化", "全國加油", "台灣高速鐵路"],
    "訂閱服務": ["OpenAI", "Netflix", "Amazon Web Services", "宜睿智慧", "Spotify",
                 "中華電信", "台灣大哥大", "遠傳電信"],
    "餐飲": ["東興紅茶", "丞品茶舖", "星艾嵐", "大貴豆漿", "優食台灣", "富胖達", "饗樂餐飲", "和德昌",
             "王品", "晶元滿", "百佳益", "金丞餐飲", "思饗", "強鈞婷", "桔岡", "統一超商", "全家便利商店",
             "萊爾富", "來來超商", "統一星巴克", "路易莎", "美食達人", "安心食品"],
    "娛樂": ["秀泰", "九族文化村", "野美國際", "化石先生", "國立傳統藝術中心", "Valve", "Xsolla", "威秀"],
    "購物": ["蝦皮", "啦啦寶都", "漢神", "樂比亞", "富邦媒體", "網路家庭", "屈臣氏", "康是美", "寶雅",
             "全聯", "家樂福", "好市多", "美廉社"],
    "居家": ["冠星生活館", "富棋文化"],
}
ITEM_RULES: dict[str, list[str]] = {
    "交通": ["停車"],
}


def upgrade() -> None:
    with op.batch_alter_table("sync_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("categorised_count", sa.Integer(), nullable=False, server_default="0"))

    conn = op.get_bind()
    cats = dict(conn.execute(sa.text("SELECT name, id FROM categories")).all())
    now = int(time.time())
    for match_type, table in (("merchant_keyword", MERCHANT_RULES), ("item_keyword", ITEM_RULES)):
        for cat_name, patterns in table.items():
            cat_id = cats.get(cat_name)
            if cat_id is None:
                continue
            for pattern in patterns:
                conn.execute(sa.text(
                    "INSERT OR IGNORE INTO category_rules (match_type, pattern, category_id, payment_method_id,"
                    " priority, hit_count, created_at) VALUES (:t, :p, :c, NULL, :prio, 0, :now)"),
                    {"t": match_type, "p": pattern, "c": cat_id, "prio": SEED_PRIORITY, "now": now})


def downgrade() -> None:
    conn = op.get_bind()
    for match_type, table in (("merchant_keyword", MERCHANT_RULES), ("item_keyword", ITEM_RULES)):
        for patterns in table.values():
            for pattern in patterns:
                conn.execute(sa.text(
                    "DELETE FROM category_rules WHERE match_type = :t AND pattern = :p AND priority = :prio"
                    " AND hit_count = 0"), {"t": match_type, "p": pattern, "prio": SEED_PRIORITY})
    with op.batch_alter_table("sync_runs", schema=None) as batch_op:
        batch_op.drop_column("categorised_count")
