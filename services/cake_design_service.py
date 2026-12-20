"""Custom Cake Designer catalogue and server-side pricing.

The catalogue lives in application config (``CUSTOM_CAKE_OPTIONS``). Prices are
always recomputed on the server from the persisted option keys; any price sent
by the client is ignored.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from flask import current_app

from exceptions import ValidationError


def get_options():
    return current_app.config.get("CUSTOM_CAKE_OPTIONS", {}) or {}


def _index(options, group):
    return {str(item.get("key")): item for item in (options.get(group) or [])}


def _normalise_key(raw, options, group, *, required=True, default=None):
    index = _index(options, group)
    key = (raw or "").strip()
    if not key:
        if required:
            raise ValidationError(f"Please choose a {group[:-1]} option.")
        key = default
    if key not in index:
        raise ValidationError(f"That {group[:-1]} option is not available.")
    return index[key]


def _parse_required_date(raw, *, today=None):
    today = today or date.today()
    min_days = int(current_app.config.get("CUSTOM_CAKE_MIN_LEAD_DAYS", 1))
    max_days = int(current_app.config.get("CUSTOM_CAKE_MAX_LEAD_DAYS", 30))
    earliest = today + timedelta(days=min_days)
    latest = today + timedelta(days=max_days)
    if not raw:
        raise ValidationError("Please pick the date you need the cake.")
    if isinstance(raw, datetime):
        value = raw.date()
    elif isinstance(raw, date):
        value = raw
    else:
        try:
            value = datetime.strptime(str(raw).strip(), "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValidationError("Please pick a valid required date.") from exc
    if value < earliest:
        raise ValidationError(
            f"Custom cakes need at least {min_days} day(s) of notice."
        )
    if value > latest:
        raise ValidationError(
            f"Please choose a date within the next {max_days} days."
        )
    return value


def resolve_design(form, *, today=None):
    """Validate a submitted design and return normalised fields + price.

    ``form`` is any mapping/dict-like (e.g. ``request.form``). Raises
    ``ValidationError`` when a required selection is missing or invalid.
    """
    options = get_options()

    size = _normalise_key(form.get("size"), options, "sizes", required=True)
    flavour = _normalise_key(
        form.get("flavour"), options, "flavours", required=True, default="chocolate"
    )
    frosting = _normalise_key(
        form.get("frosting"), options, "frostings", required=True, default="buttercream"
    )
    design = _normalise_key(
        form.get("design"), options, "designs", required=True, default="classic"
    )

    eggless_raw = str(form.get("eggless", "")).strip().lower()
    eggless = eggless_raw in {"1", "true", "yes", "on"}

    message = (form.get("message") or "").strip()
    max_len = int(current_app.config.get("CUSTOM_CAKE_MESSAGE_MAX_LENGTH", 60))
    if len(message) > max_len:
        raise ValidationError(f"Cake message must be {max_len} characters or fewer.")

    required_date = _parse_required_date(form.get("required_date"), today=today)

    surcharge = (
        int(flavour.get("price") or 0)
        + int(frosting.get("price") or 0)
        + int(design.get("price") or 0)
        + (
            int(options.get("eggless_surcharge") or 0)
            if eggless
            else 0
        )
    )
    unit_price = Decimal(str(size.get("price") or 0)) + Decimal(str(surcharge))

    summary_parts = [size.get("label"), flavour.get("label"), frosting.get("label"),
                     design.get("label")]
    if eggless:
        summary_parts.append("Eggless")
    summary_text = " · ".join(part for part in summary_parts if part)
    if message:
        summary_text = f"{summary_text} — “{message}”"

    return {
        "size_key": size["key"],
        "flavour_key": flavour["key"],
        "frosting_key": frosting["key"],
        "design_key": design["key"],
        "eggless": eggless,
        "message": message,
        "required_date": required_date,
        "unit_price": unit_price,
        "summary_text": summary_text,
    }


def earliest_date(today=None):
    today = today or date.today()
    return today + timedelta(
        days=int(current_app.config.get("CUSTOM_CAKE_MIN_LEAD_DAYS", 1))
    )
