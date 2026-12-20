"""Delivery pricing engine.

This service is the single source of truth for delivery fees whenever a
``DeliveryPricingConfig`` row exists for a branch. It applies one deterministic
priority order so that pricing rules never conflict:

1. Availability is checked by the caller (``DeliveryZoneService``).
2. Maximum delivery distance is enforced (``DeliveryPricingConfig``).
3. The best matching distance-band rule (``DeliveryPricingRule``) is selected.
4. The zone fee is used when a rule matches, otherwise the base fee applies.
5. A per-kilometre fee is added only when no zone rule matched.
6. The free-delivery threshold (order value) zeroes the standard fee.
7. Additional charges (express, peak hour) are added last.

When no config exists the engine returns ``None`` and callers fall back to the
legacy distance-band behaviour in ``DeliveryZoneService`` (fully backward
compatible).
"""

from dataclasses import dataclass, field
from datetime import datetime, time
from decimal import Decimal, ROUND_HALF_UP

from models import (
    DeliveryPricingConfig,
    DeliveryPricingRule,
)

TWO_PLACES = Decimal("0.01")


def _money(value):
    return Decimal(str(value or 0)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _parse_clock(value):
    if not value:
        return None
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


@dataclass
class DeliveryPricingBreakdown:
    fee: Decimal
    base_fee: Decimal = Decimal("0.00")
    zone_fee: Decimal = Decimal("0.00")
    distance_fee: Decimal = Decimal("0.00")
    express_fee: Decimal = Decimal("0.00")
    peak_fee: Decimal = Decimal("0.00")
    free_applied: bool = False
    rule_source: str = "base"
    rule_name: str | None = None
    is_peak_hour: bool = False
    components: list = field(default_factory=list)

    def as_dict(self):
        return {
            "fee": float(self.fee),
            "base_fee": float(self.base_fee),
            "zone_fee": float(self.zone_fee),
            "distance_fee": float(self.distance_fee),
            "express_fee": float(self.express_fee),
            "peak_fee": float(self.peak_fee),
            "free_applied": self.free_applied,
            "rule_source": self.rule_source,
            "rule_name": self.rule_name,
            "is_peak_hour": self.is_peak_hour,
        }


class DeliveryPricingService:
    def __init__(self, config=None):
        self.config = config

    # ---- lookups -------------------------------------------------------
    def get_config(self, branch_id):
        if not branch_id:
            return None
        return DeliveryPricingConfig.query.filter_by(branch_id=branch_id).first()

    def active_rules(self, branch_id):
        return (
            DeliveryPricingRule.query.filter(
                DeliveryPricingRule.is_active.is_(True),
                (DeliveryPricingRule.branch_id == branch_id)
                | (DeliveryPricingRule.branch_id.is_(None)),
            )
            .order_by(
                DeliveryPricingRule.priority.asc(),
                DeliveryPricingRule.min_distance_km.asc(),
            )
            .all()
        )

    def has_config(self, branch_id):
        config = self.get_config(branch_id)
        return bool(config and config.is_active)

    def exceeds_max_distance(self, branch_id, distance_km):
        config = self.get_config(branch_id)
        if not config or not config.is_active or distance_km is None:
            return False
        limit = config.maximum_delivery_distance_km
        if not limit or Decimal(str(limit)) <= 0:
            return False
        return Decimal(str(distance_km)) > Decimal(str(limit))

    def max_distance(self, branch_id):
        config = self.get_config(branch_id)
        if not config or not config.is_active:
            return None
        limit = config.maximum_delivery_distance_km
        if not limit or Decimal(str(limit)) <= 0:
            return None
        return Decimal(str(limit))

    def is_peak_hour(self, branch_id, at_time=None):
        config = self.get_config(branch_id)
        if not config or not config.is_active:
            return False
        start = _parse_clock(config.peak_hours_start)
        end = _parse_clock(config.peak_hours_end)
        if not start or not end:
            return False
        moment = at_time or datetime.now().time()
        if start <= end:
            return start <= moment < end
        # Overnight window (e.g. 22:00 - 02:00)
        return moment >= start or moment < end

    # ---- matching ------------------------------------------------------
    def _match_rule(self, rules, distance_km):
        if distance_km is None:
            return None
        distance = Decimal(str(distance_km))
        for rule in rules:
            lower = Decimal(str(rule.min_distance_km or 0))
            upper = Decimal(str(rule.max_distance_km or 0))
            if distance == 0 and lower == 0:
                return rule
            if lower < distance <= upper:
                return rule
        return None

    # ---- main entry ----------------------------------------------------
    def calculate(
        self,
        *,
        branch_id,
        distance_km=None,
        subtotal=0,
        is_express=False,
        is_peak=None,
        at_time=None,
    ):
        config = self.get_config(branch_id)
        if not config or not config.is_active:
            return None

        breakdown = DeliveryPricingBreakdown(fee=Decimal("0.00"))
        distance = (
            Decimal(str(distance_km)) if distance_km is not None else None
        )

        # 3 + 4: identify zone / base fee
        rule = self._match_rule(self.active_rules(branch_id), distance)
        if rule is not None:
            breakdown.zone_fee = _money(rule.fee)
            breakdown.rule_source = "zone"
            breakdown.rule_name = rule.name
        else:
            breakdown.base_fee = _money(config.base_fee)
            breakdown.rule_source = "base"

        fee = breakdown.zone_fee + breakdown.base_fee

        # 5: additional per-km fee only when no zone rule matched
        if rule is None and distance is not None and config.per_km_fee:
            breakdown.distance_fee = _money(Decimal(str(config.per_km_fee)) * distance)
            fee += breakdown.distance_fee

        # 6: free-delivery threshold (order value)
        threshold = _money(config.free_delivery_threshold)
        if threshold > 0 and _money(subtotal) >= threshold:
            breakdown.free_applied = True
            fee = Decimal("0.00")

        # 7: additional charges
        if is_express and config.express_delivery_fee:
            breakdown.express_fee = _money(config.express_delivery_fee)
            fee += breakdown.express_fee

        peak = self.is_peak_hour(branch_id, at_time=at_time) if is_peak is None else bool(is_peak)
        breakdown.is_peak_hour = peak
        if peak and config.peak_hour_fee:
            breakdown.peak_fee = _money(config.peak_hour_fee)
            fee += breakdown.peak_fee

        breakdown.fee = _money(fee)
        breakdown.components = self._components(breakdown)
        return breakdown

    @staticmethod
    def _components(breakdown):
        parts = []
        if breakdown.zone_fee:
            parts.append({"label": "Zone fee", "amount": float(breakdown.zone_fee)})
        if breakdown.base_fee:
            parts.append({"label": "Base fee", "amount": float(breakdown.base_fee)})
        if breakdown.distance_fee:
            parts.append({"label": "Distance fee", "amount": float(breakdown.distance_fee)})
        if breakdown.free_applied:
            parts.append({"label": "Free delivery applied", "amount": 0.0})
        if breakdown.express_fee:
            parts.append({"label": "Express fee", "amount": float(breakdown.express_fee)})
        if breakdown.peak_fee:
            parts.append({"label": "Peak hour fee", "amount": float(breakdown.peak_fee)})
        return parts