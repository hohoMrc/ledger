"""Rule-based, explainable categorisation (spec §6). Priority, first hit wins:

1. manual (never overridden — callers only classify uncategorised transactions)
2. seller_tax_id exact rule
3. merchant keyword rule
4. item keyword rule (several categories hit -> the one with the largest item share)
5. MCP seller.category mapping
6. nothing -> category_id NULL, goes to the inbox
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger.models import CategoryRule, Invoice, SellerCategoryMap, Transaction
from ledger.money import format_cents
from ledger.timeutil import now_ts


@dataclass
class Classification:
    category_id: int | None
    payment_method_id: int | None
    source: str  # rule | seller_category | none
    reason: str
    rule: CategoryRule | None = None


NONE = Classification(None, None, "none", "")


def _rules(session: Session, match_type: str) -> list[CategoryRule]:
    rules = session.scalars(select(CategoryRule).where(CategoryRule.match_type == match_type)).all()
    return sorted(rules, key=lambda r: (-r.priority, -len(r.pattern), r.id))


def classify_invoice(session: Session, invoice: Invoice) -> Classification:
    if invoice.seller_tax_id:
        for rule in _rules(session, "seller_tax_id"):
            if rule.pattern == invoice.seller_tax_id:
                return Classification(rule.category_id, rule.payment_method_id, "rule",
                                      f"規則：統編 {rule.pattern} → {rule.category.name}", rule)

    names = f"{invoice.seller_name} {invoice.seller_parent_name}".lower()
    for rule in _rules(session, "merchant_keyword"):
        if rule.pattern.lower() in names:
            return Classification(rule.category_id, rule.payment_method_id, "rule",
                                  f"規則：店名含「{rule.pattern}」→ {rule.category.name}", rule)

    hits: dict[int, tuple[int, CategoryRule]] = {}
    for rule in _rules(session, "item_keyword"):
        matched = [i for i in invoice.items if rule.pattern.lower() in i.name.lower()]
        if matched and rule.category_id not in hits:
            hits[rule.category_id] = (sum(abs(i.subtotal_cents) for i in matched), rule)
    if hits:
        best_cat, (best_amount, best_rule) = max(hits.items(), key=lambda kv: kv[1][0])
        reason = f"規則：品項含「{best_rule.pattern}」→ {best_rule.category.name}"
        if len(hits) > 1:
            reason += f"（多個分類命中，取品項金額最高者 {format_cents(best_amount)}）"
        return Classification(best_cat, best_rule.payment_method_id, "rule", reason, best_rule)

    if invoice.seller_category:
        mapped = session.get(SellerCategoryMap, invoice.seller_category)
        if mapped is not None:
            return Classification(mapped.category_id, None, "seller_category",
                                  f"發票賣方分類 {invoice.seller_category} → {mapped.category.name}")
    return NONE


def apply_classification(tx: Transaction, result: Classification) -> None:
    """Fill an uncategorised transaction. Never touches a manual category or an
    already-marked payment method."""
    if tx.category_source == "manual":
        return
    if result.category_id is not None:
        tx.category_id = result.category_id
        tx.category_source = result.source
        tx.category_reason = result.reason
        if result.rule is not None:
            result.rule.hit_count += 1
    if result.payment_method_id is not None and tx.payment_method_id is None:
        tx.payment_method_id = result.payment_method_id


def remember_merchant(session: Session, tx: Transaction, category_id: int,
                      payment_method_id: int | None = None) -> CategoryRule | None:
    """'記住這家店': a seller_tax_id rule when the invoice has one, else a merchant
    keyword rule on the store name. Updates the rule if one already exists."""
    invoice = tx.invoice
    if invoice is not None and invoice.seller_tax_id:
        match_type, pattern = "seller_tax_id", invoice.seller_tax_id
    elif tx.merchant_name.strip():
        match_type, pattern = "merchant_keyword", tx.merchant_name.strip()
    else:
        return None
    rule = session.scalars(select(CategoryRule).where(
        CategoryRule.match_type == match_type, CategoryRule.pattern == pattern)).first()
    if rule is None:
        rule = CategoryRule(match_type=match_type, pattern=pattern, category_id=category_id,
                            payment_method_id=payment_method_id, priority=0, hit_count=0, created_at=now_ts())
        session.add(rule)
    else:
        rule.category_id = category_id
        if payment_method_id is not None:
            rule.payment_method_id = payment_method_id
    session.flush()
    return rule


def _reclassify_candidates(session: Session) -> list[Transaction]:
    """Active invoice transactions with no category that the owner did not leave
    uncategorised on purpose (category_source 'manual')."""
    return list(session.scalars(select(Transaction).where(
        Transaction.category_id.is_(None), Transaction.status.in_(("active", "draft")),
        Transaction.invoice_id.is_not(None), Transaction.category_source != "manual")))


@dataclass
class ReclassifyPreview:
    candidates: int
    hits: int
    by_category: list[tuple[str, int]]
    by_rule: list[tuple[str, int]]


def preview_reclassify(session: Session) -> ReclassifyPreview:
    """Dry run: what `apply_rules_to_uncategorised` would do. Writes nothing."""
    from collections import Counter

    cats: Counter[str] = Counter()
    rules: Counter[str] = Counter()
    txs = _reclassify_candidates(session)
    for tx in txs:
        result = classify_invoice(session, tx.invoice)
        if result.category_id is not None:
            from ledger.models import Category
            cats[session.get(Category, result.category_id).name] += 1
            rules[result.reason] += 1
    return ReclassifyPreview(len(txs), sum(cats.values()), cats.most_common(), rules.most_common(30))


def apply_rules_to_uncategorised(session: Session) -> int:
    """Re-run classification over uncategorised invoice transactions (never manual ones)."""
    changed = 0
    for tx in _reclassify_candidates(session):
        result = classify_invoice(session, tx.invoice)
        if result.category_id is not None:
            apply_classification(tx, result)
            tx.updated_at = now_ts()
            changed += 1
    return changed
