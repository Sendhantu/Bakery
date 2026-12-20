from datetime import datetime
from decimal import Decimal

from models import PricingRule, ProductionBatch
from clock import bakery_local_datetime, utcnow


class PricingService:
    def resolve_product_price(self, product, variant=None, *, at=None):
        price = Decimal(str((variant.price if variant else product.base_price) or 0))
        now = at or utcnow()
        applied_rule = None
        season_day = bakery_local_datetime(now).date()
        if (
            product.seasonal_price is not None and product.seasonal_from and product.seasonal_until
            and product.seasonal_from <= season_day <= product.seasonal_until
            and (variant is None or product.variants.count() <= 1)
        ):
            return {"price": product.seasonal_price, "rule": None, "original_price": price}

        rules = (
            PricingRule.query.filter_by(is_active=True)
            .order_by(PricingRule.created_at.desc())
            .all()
        )
        for rule in rules:
            if rule.category_id and product.category_id != rule.category_id:
                continue
            if rule.branch_id and not self._rule_applies_to_branch(rule, variant):
                continue
            if rule.starts_at and now < rule.starts_at:
                continue
            if rule.ends_at and now > rule.ends_at:
                continue
            if rule.applies_after_hour is not None and now.hour < int(rule.applies_after_hour):
                continue
            if rule.rule_type == "aging_discount" and not self._batch_is_old_enough(
                product.id, rule.max_batch_age_hours
            ):
                continue

            discount = Decimal(str(rule.percent_discount or 0)) / Decimal("100")
            if discount <= 0:
                continue
            applied_rule = rule
            price = (price * (Decimal("1") - discount)).quantize(Decimal("0.01"))
            break

        return {
            "price": price,
            "rule": applied_rule,
            "original_price": Decimal(str((variant.price if variant else product.base_price) or 0)),
        }

    def _rule_applies_to_branch(self, rule, variant=None):
        if not rule.branch_id:
            return True
        return bool(variant and variant.branch_id == rule.branch_id)

    def _batch_is_old_enough(self, product_id, max_batch_age_hours):
        if not max_batch_age_hours:
            return True
        batch = (
            ProductionBatch.query.filter_by(product_id=product_id)
            .order_by(ProductionBatch.produced_at.desc())
            .first()
        )
        if batch is None or batch.produced_at is None:
            return False
        age_hours = (utcnow() - batch.produced_at).total_seconds() / 3600
        return age_hours >= int(max_batch_age_hours)
