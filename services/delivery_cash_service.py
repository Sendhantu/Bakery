from decimal import Decimal, InvalidOperation

from exceptions import ValidationError
from models import (
    CASH_ACCOUNT_STATUS_LABELS,
    CASH_STATUS_TRANSITIONS,
    DeliveryCashLedger,
    SalaryRecord,
    db,
)
from clock import utcnow


LEDGER_INCREASE_ACTIONS = {"cod_collected"}
LEDGER_DECREASE_ACTIONS = {
    "cash_handover",
    "salary_deduction",
    "vendor_payout_deduction",
    "cash_adjustment",
}
ALL_LEDGER_ACTIONS = LEDGER_INCREASE_ACTIONS | LEDGER_DECREASE_ACTIONS

ENTRY_PENDING = "PENDING"
ENTRY_VERIFIED = "VERIFIED"
ENTRY_REVERSED = "REVERSED"

RECOVERY_METHODS = {"salary_deduction", "vendor_payout_deduction"}

DEFAULT_ACCOUNT_STATUS = "COLLECTION_PENDING"


class DeliveryCashService:
    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _decimal(self, value, label="amount"):
        try:
            amount = Decimal(str(value or 0)).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValidationError(f"Please enter a valid {label}.") from exc
        if amount <= 0:
            raise ValidationError(f"{label.title()} must be greater than zero.")
        return amount

    def _effect(self, entry):
        """Signed cash impact of a single ledger entry on the rider balance."""
        if (entry.status or ENTRY_VERIFIED).upper() == ENTRY_REVERSED:
            return Decimal("0.00")
        amount = Decimal(str(entry.amount or 0))
        if entry.action in LEDGER_INCREASE_ACTIONS:
            return amount
        if entry.action == "cash_handover":
            return -amount if (entry.status or "").upper() == ENTRY_VERIFIED else Decimal("0.00")
        if entry.action in LEDGER_DECREASE_ACTIONS:
            return -amount
        return Decimal("0.00")

    def _entries_for_agent(self, agent_id):
        return (
            DeliveryCashLedger.query.filter_by(agent_id=agent_id)
            .order_by(DeliveryCashLedger.created_at.asc(), DeliveryCashLedger.id.asc())
            .all()
        )

    def current_balance(self, agent_id):
        """Cash currently held by the rider (collected - verified handovers - recoveries)."""
        total = Decimal("0.00")
        for entry in self._entries_for_agent(agent_id):
            total += self._effect(entry)
        return total

    def agent_balances(self, agent_ids):
        return {agent_id: self.current_balance(agent_id) for agent_id in agent_ids}

    def _rebuild_running_balance(self, agent_id):
        """Recompute previous/after balances so the running column stays truthful."""
        running = Decimal("0.00")
        for entry in self._entries_for_agent(agent_id):
            entry.previous_balance = running
            running += self._effect(entry)
            entry.balance_after = running

    def _find_by_ref(self, transaction_ref):
        if not transaction_ref:
            return None
        return DeliveryCashLedger.query.filter_by(
            transaction_ref=transaction_ref
        ).first()

    def _find_handover_by_reference(self, agent_id, reference):
        if not reference:
            return None
        return (
            DeliveryCashLedger.query.filter_by(
                agent_id=agent_id,
                action="cash_handover",
                reference=reference,
            )
            .filter(DeliveryCashLedger.status != ENTRY_REVERSED)
            .first()
        )

    # ------------------------------------------------------------------
    # writes
    # ------------------------------------------------------------------
    def _record_entry(
        self,
        *,
        agent_id,
        action,
        amount,
        actor_id=None,
        order_id=None,
        payment_mode="CASH",
        recovery_method=None,
        notes="",
        status=ENTRY_VERIFIED,
        transaction_ref=None,
        reference=None,
        received_by=None,
        order_due=None,
        verified_by=None,
        verified_at=None,
    ):
        amount = self._decimal(amount)
        if action not in ALL_LEDGER_ACTIONS:
            raise ValidationError("Choose a valid cash ledger action.")

        status = (status or ENTRY_VERIFIED).strip().upper()
        if status not in {ENTRY_PENDING, ENTRY_VERIFIED}:
            raise ValidationError("Choose a valid verification status.")

        balance = self.current_balance(agent_id)
        if action in LEDGER_INCREASE_ACTIONS:
            effect = amount
        elif action in LEDGER_DECREASE_ACTIONS:
            if amount > balance:
                raise ValidationError(
                    "Amount cannot be greater than the rider cash balance."
                )
            # Pending handovers do not reduce cash held until verified.
            effect = Decimal("0.00") if status == ENTRY_PENDING else -amount
        else:  # pragma: no cover - guarded above
            raise ValidationError("Choose a valid cash ledger action.")

        entry = DeliveryCashLedger(
            agent_id=agent_id,
            order_id=order_id,
            action=action,
            amount=amount,
            previous_balance=balance,
            balance_after=balance + effect,
            payment_mode=(payment_mode or "CASH").strip().upper(),
            recovery_method=recovery_method,
            order_due=order_due,
            status=status,
            transaction_ref=(transaction_ref or None),
            reference=(reference or "").strip() or None,
            received_by=(received_by or "").strip() or None,
            notes=(notes or "").strip() or None,
            recorded_by=actor_id,
            verified_by=verified_by,
            verified_at=verified_at,
        )
        db.session.add(entry)
        db.session.flush()
        self._rebuild_running_balance(agent_id)
        return entry

    def record_cod_collection(
        self,
        *,
        agent_id,
        order_id,
        amount,
        payment_mode="CASH",
        actor_id=None,
        transaction_ref=None,
        order_due=None,
        notes=None,
    ):
        if transaction_ref:
            existing = self._find_by_ref(transaction_ref)
            if existing is not None:
                return existing
        payment_mode = (payment_mode or "CASH").strip().upper()
        if payment_mode != "CASH":
            return None
        return self._record_entry(
            agent_id=agent_id,
            order_id=order_id,
            action="cod_collected",
            amount=amount,
            payment_mode=payment_mode,
            actor_id=actor_id,
            transaction_ref=transaction_ref,
            order_due=order_due,
            notes=notes or "COD cash collected from customer.",
        )

    def record_handover(
        self,
        *,
        agent_id,
        amount,
        actor_id=None,
        notes="",
        received_by=None,
        reference=None,
        verified=True,
        transaction_ref=None,
    ):
        if transaction_ref:
            existing = self._find_by_ref(transaction_ref)
            if existing is not None:
                return existing
        duplicate = self._find_handover_by_reference(agent_id, reference)
        if duplicate is not None:
            raise ValidationError(
                "A handover with this reference has already been recorded."
            )
        status = ENTRY_VERIFIED if verified else ENTRY_PENDING
        entry = self._record_entry(
            agent_id=agent_id,
            action="cash_handover",
            amount=amount,
            actor_id=actor_id,
            status=status,
            transaction_ref=transaction_ref,
            reference=reference,
            received_by=received_by,
            notes=notes or "Cash handed over to store.",
            verified_by=actor_id if status == ENTRY_VERIFIED else None,
            verified_at=utcnow() if status == ENTRY_VERIFIED else None,
        )
        return entry

    def verify_handover(self, entry_id, actor_id=None):
        entry = db.session.get(DeliveryCashLedger, entry_id)
        if entry is None or entry.action != "cash_handover":
            raise ValidationError("Cash handover not found.")
        if (entry.status or "").upper() != ENTRY_PENDING:
            raise ValidationError("Only pending handovers can be verified.")
        entry.status = ENTRY_VERIFIED
        entry.verified_by = actor_id
        entry.verified_at = utcnow()
        balance = self.current_balance(entry.agent_id)
        if Decimal(str(entry.amount or 0)) > balance:
            raise ValidationError(
                "Amount cannot be greater than the rider cash balance."
            )
        db.session.flush()
        self._rebuild_running_balance(entry.agent_id)
        return entry

    def record_recovery(
        self,
        *,
        agent,
        amount,
        recovery_method,
        actor_id=None,
        notes="",
        transaction_ref=None,
    ):
        recovery_method = (recovery_method or "").strip().lower()
        if recovery_method not in RECOVERY_METHODS:
            raise ValidationError("Choose salary deduction or vendor payout deduction.")
        if recovery_method == "salary_deduction" and not agent.user_id:
            raise ValidationError(
                "Salary deduction requires an employee-linked rider account."
            )
        if transaction_ref:
            existing = self._find_by_ref(transaction_ref)
            if existing is not None:
                return existing

        entry = self._record_entry(
            agent_id=agent.id,
            action=recovery_method,
            amount=amount,
            actor_id=actor_id,
            recovery_method=recovery_method,
            transaction_ref=transaction_ref,
            notes=notes or recovery_method.replace("_", " ").title(),
        )
        if recovery_method == "salary_deduction":
            today = utcnow().date()
            db.session.add(
                SalaryRecord(
                    user_id=agent.user_id,
                    branch_id=agent.branch_id,
                    period_start=today,
                    period_end=today,
                    amount=-entry.amount,
                    status="deducted",
                    notes=(
                        "Delivery COD cash shortage recovery: "
                        f"{notes or 'cash not handed over'}"
                    ),
                )
            )
        return entry

    def set_cash_status(self, agent, new_status, actor_id=None):
        """Update the rider's overall cash account status.

        This never changes financial totals - it is a workflow marker only.
        """
        new_status = (new_status or "").strip().upper()
        if new_status not in CASH_ACCOUNT_STATUS_LABELS:
            raise ValidationError("Choose a valid cash status.")
        current = (agent.cash_status or DEFAULT_ACCOUNT_STATUS).upper()
        if new_status == current:
            return agent
        allowed = CASH_STATUS_TRANSITIONS.get(current, set())
        if new_status not in allowed:
            raise ValidationError(
                f"Cannot move cash status from "
                f"{CASH_ACCOUNT_STATUS_LABELS.get(current, current)} to "
                f"{CASH_ACCOUNT_STATUS_LABELS.get(new_status, new_status)}."
            )
        agent.cash_status = new_status
        db.session.flush()
        return agent

    # ------------------------------------------------------------------
    # reads
    # ------------------------------------------------------------------
    def order_collected_total(self, order_id, agent_id=None):
        query = DeliveryCashLedger.query.filter_by(
            order_id=order_id, action="cod_collected"
        )
        if agent_id is not None:
            query = query.filter_by(agent_id=agent_id)
        total = Decimal("0.00")
        for entry in query.all():
            if (entry.status or ENTRY_VERIFIED).upper() != ENTRY_REVERSED:
                total += Decimal(str(entry.amount or 0))
        return total

    def order_remaining_due(self, order, agent_id=None):
        due = Decimal(str(order.total or 0))
        collected = self.order_collected_total(order.id, agent_id)
        remaining = due - collected
        return remaining if remaining > 0 else Decimal("0.00")

    def agent_summary(self, agent_id):
        entries = self._entries_for_agent(agent_id)
        cash_collected = Decimal("0.00")
        cash_handed_over = Decimal("0.00")
        handover_pending = Decimal("0.00")
        recoveries = Decimal("0.00")
        adjustments = Decimal("0.00")
        order_collected = {}
        order_due = {}
        for entry in entries:
            if (entry.status or ENTRY_VERIFIED).upper() == ENTRY_REVERSED:
                continue
            amount = Decimal(str(entry.amount or 0))
            if entry.action == "cod_collected":
                cash_collected += amount
                order_collected[entry.order_id] = (
                    order_collected.get(entry.order_id, Decimal("0.00")) + amount
                )
                if entry.order_due is not None:
                    order_due[entry.order_id] = max(
                        order_due.get(entry.order_id, Decimal("0.00")),
                        Decimal(str(entry.order_due or 0)),
                    )
            elif entry.action == "cash_handover":
                if (entry.status or "").upper() == ENTRY_VERIFIED:
                    cash_handed_over += amount
                else:
                    handover_pending += amount
            elif entry.action in RECOVERY_METHODS:
                recoveries += amount
            elif entry.action == "cash_adjustment":
                adjustments += amount

        remaining_customer_due = Decimal("0.00")
        for order_id, collected in order_collected.items():
            due = order_due.get(order_id, Decimal("0.00"))
            if due > collected:
                remaining_customer_due += due - collected

        cash_held = cash_collected - cash_handed_over - recoveries - adjustments
        if cash_held < 0:
            cash_held = Decimal("0.00")
        return {
            "cash_collected": cash_collected,
            "cash_handed_over": cash_handed_over,
            "handover_pending": handover_pending,
            "recoveries": recoveries,
            "adjustments": adjustments,
            "cash_held": cash_held,
            "remaining_customer_due": remaining_customer_due,
            "unresolved_shortage": cash_held,
            "outstanding": cash_held,
        }
