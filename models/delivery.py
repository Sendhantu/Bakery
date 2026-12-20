from clock import utcnow
from .base import db


PINCODE_SERVICE_STATUSES = ("supported", "partial", "blocked")

DELIVERY_WEEKDAYS = (
    (0, "Monday"),
    (1, "Tuesday"),
    (2, "Wednesday"),
    (3, "Thursday"),
    (4, "Friday"),
    (5, "Saturday"),
    (6, "Sunday"),
)
DELIVERY_WEEKDAY_LABELS = dict(DELIVERY_WEEKDAYS)

DELIVERY_ISSUE_TYPES = (
    ("DELIVERY_FAILED", "Delivery Failed"),
    ("DAMAGED_PACKAGE", "Damaged Package"),
    ("WRONG_ADDRESS", "Wrong Address"),
    ("CUSTOMER_UNAVAILABLE", "Customer Unavailable"),
    ("DELAYED", "Delayed Delivery"),
    ("PAYMENT_ISSUE", "Payment Issue"),
    ("OTHER", "Other"),
)
DELIVERY_ISSUE_TYPE_LABELS = dict(DELIVERY_ISSUE_TYPES)

DELIVERY_ISSUE_STATUSES = (
    ("open", "Open"),
    ("in_progress", "In Progress"),
    ("resolved", "Resolved"),
    ("closed", "Closed"),
)
DELIVERY_ISSUE_STATUS_LABELS = dict(DELIVERY_ISSUE_STATUSES)
DELIVERY_ISSUE_RESOLVED_STATUSES = ("resolved", "closed")

# Delivery cash ledger action types (mirrors services.delivery_cash_service).
CASH_LEDGER_ACTIONS = (
    ("cod_collected", "COD Collected"),
    ("cash_handover", "Cash Handover"),
    ("salary_deduction", "Salary Deduction"),
    ("vendor_payout_deduction", "Vendor Payout Deduction"),
    ("cash_adjustment", "Cash Adjustment"),
)
CASH_LEDGER_ACTION_LABELS = dict(CASH_LEDGER_ACTIONS)

# Verification state of a single ledger entry.
CASH_ENTRY_STATUSES = (
    ("PENDING", "Pending Verification"),
    ("VERIFIED", "Verified"),
    ("REVERSED", "Reversed"),
)
CASH_ENTRY_STATUS_LABELS = dict(CASH_ENTRY_STATUSES)

# Overall per-agent cash account status shown on the detail page.
CASH_ACCOUNT_STATUSES = (
    ("COLLECTION_PENDING", "Collection Pending"),
    ("PARTIALLY_COLLECTED", "Partially Collected"),
    ("COLLECTED", "Collected"),
    ("HANDOVER_PENDING", "Handover Pending"),
    ("PARTIALLY_HANDED_OVER", "Partially Handed Over"),
    ("HANDED_OVER", "Handed Over / Verified"),
    ("SHORTAGE_UNDER_REVIEW", "Shortage Under Review"),
    ("SHORTAGE_RECOVERED", "Shortage Recovered"),
)
CASH_ACCOUNT_STATUS_LABELS = dict(CASH_ACCOUNT_STATUSES)

CASH_STATUS_TRANSITIONS = {
    "COLLECTION_PENDING": {"PARTIALLY_COLLECTED", "COLLECTED", "HANDOVER_PENDING"},
    "PARTIALLY_COLLECTED": {"COLLECTED", "HANDOVER_PENDING"},
    "COLLECTED": {"HANDOVER_PENDING", "PARTIALLY_HANDED_OVER", "HANDED_OVER"},
    "HANDOVER_PENDING": {
        "PARTIALLY_HANDED_OVER",
        "HANDED_OVER",
        "SHORTAGE_UNDER_REVIEW",
    },
    "PARTIALLY_HANDED_OVER": {"HANDED_OVER", "SHORTAGE_UNDER_REVIEW"},
    "HANDED_OVER": {"SHORTAGE_UNDER_REVIEW", "COLLECTION_PENDING"},
    "SHORTAGE_UNDER_REVIEW": {"SHORTAGE_RECOVERED", "HANDOVER_PENDING"},
    "SHORTAGE_RECOVERED": {"COLLECTION_PENDING", "HANDED_OVER"},
}


class DeliveryZoneSetting(db.Model):
    __tablename__ = "delivery_zone_settings"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"), unique=True)
    store_latitude = db.Column(db.Float)
    store_longitude = db.Column(db.Float)
    max_radius_km = db.Column(db.Numeric(8, 2), default=7, nullable=False)
    free_radius_km = db.Column(db.Numeric(8, 2), default=3, nullable=False)
    min_order_value = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    extra_fee = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    is_delivery_enabled = db.Column(db.Boolean, default=True, nullable=False)
    is_pickup_enabled = db.Column(db.Boolean, default=True, nullable=False)
    availability_json = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    branch = db.relationship("Branch", backref=db.backref("delivery_zone_setting", uselist=False))


class DeliveryDistanceBand(db.Model):
    __tablename__ = "delivery_distance_bands"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"))
    min_distance_km = db.Column(db.Numeric(8, 2), default=0, nullable=False)
    max_distance_km = db.Column(db.Numeric(8, 2), nullable=False)
    delivery_fee = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    branch = db.relationship("Branch", backref=db.backref("delivery_distance_bands", lazy="dynamic"))

    __table_args__ = (
        db.Index("idx_delivery_band_branch_distance", "branch_id", "min_distance_km", "max_distance_km"),
    )


class DeliveryPincodeRule(db.Model):
    __tablename__ = "delivery_pincode_rules"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"))
    pincode = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(20), default="supported", nullable=False)
    delivery_fee_override = db.Column(db.Numeric(10, 2))
    estimated_delivery_minutes = db.Column(db.Integer)
    notes = db.Column(db.Text)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    branch = db.relationship("Branch", backref=db.backref("delivery_pincode_rules", lazy="dynamic"))

    __table_args__ = (
        db.UniqueConstraint("branch_id", "pincode", name="uq_delivery_pincode_branch"),
        db.Index("idx_delivery_pincode_status", "pincode", "status"),
    )

class DeliveryPricingConfig(db.Model):
    __tablename__ = "delivery_pricing_configs"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"), unique=True)
    base_fee = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    per_km_fee = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    free_delivery_threshold = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    minimum_order_value = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    maximum_delivery_distance_km = db.Column(db.Numeric(8, 2), default=0, nullable=False)
    express_delivery_fee = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    peak_hour_fee = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    peak_hours_start = db.Column(db.String(5))
    peak_hours_end = db.Column(db.String(5))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    branch = db.relationship("Branch", backref=db.backref("delivery_pricing_config", uselist=False))


class DeliveryPricingRule(db.Model):
    __tablename__ = "delivery_pricing_rules"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"))
    name = db.Column(db.String(120), nullable=False)
    min_distance_km = db.Column(db.Numeric(8, 2), default=0, nullable=False)
    max_distance_km = db.Column(db.Numeric(8, 2), default=0, nullable=False)
    fee = db.Column(db.Numeric(10, 2), default=0, nullable=False)
    priority = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    branch = db.relationship("Branch", backref=db.backref("delivery_pricing_rules", lazy="dynamic"))

    __table_args__ = (
        db.Index("idx_delivery_pricing_rule_branch", "branch_id", "min_distance_km", "max_distance_km"),
    )


class DeliveryTimeSlot(db.Model):
    __tablename__ = "delivery_time_slots"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"))
    name = db.Column(db.String(80), nullable=False)
    start_time = db.Column(db.Time, nullable=False)
    end_time = db.Column(db.Time, nullable=False)
    max_workload = db.Column(db.Integer)
    max_orders = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    branch = db.relationship("Branch", backref=db.backref("delivery_time_slots", lazy="dynamic"))

    __table_args__ = (
        db.Index("idx_delivery_time_slot_branch", "branch_id", "sort_order"),
    )

    @property
    def label(self):
        return f"{self.start_time.strftime('%H:%M')} - {self.end_time.strftime('%H:%M')}"

    def as_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "label": self.label,
            "start_time": self.start_time.strftime("%H:%M"),
            "end_time": self.end_time.strftime("%H:%M"),
            "max_orders": self.max_orders,
            "is_active": self.is_active,
        }


class DeliveryDayAvailability(db.Model):
    __tablename__ = "delivery_day_availability"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"))
    day_of_week = db.Column(db.Integer, nullable=False)
    is_available = db.Column(db.Boolean, default=True, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        db.UniqueConstraint("branch_id", "day_of_week", name="uq_delivery_day_branch"),
    )


class DeliveryHoliday(db.Model):
    __tablename__ = "delivery_holidays"
    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"))
    date = db.Column(db.Date, nullable=False)
    label = db.Column(db.String(120))
    is_closed = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("branch_id", "date", name="uq_delivery_holiday_branch_date"),
    )


class DeliveryAgent(db.Model):
    __tablename__ = 'delivery_agents'
    id           = db.Column(db.Integer, primary_key=True)
    user_id      = db.Column(db.Integer, db.ForeignKey('users.id'))
    branch_id    = db.Column(db.Integer, db.ForeignKey('branches.id'))
    name         = db.Column(db.String(100), nullable=False)
    phone        = db.Column(db.String(20))
    availability = db.Column(db.Boolean, default=True)
    current_latitude = db.Column(db.Float)
    current_longitude = db.Column(db.Float)
    last_location_at = db.Column(db.DateTime)
    cash_status = db.Column(db.String(30), default="COLLECTION_PENDING", nullable=False)
    user         = db.relationship('User', backref=db.backref('delivery_agent_profile', uselist=False), foreign_keys=[user_id])
    deliveries   = db.relationship('Delivery', backref='agent', lazy='dynamic')
    branch       = db.relationship('Branch', backref='delivery_agents')


class Delivery(db.Model):
    __tablename__ = 'deliveries'
    id             = db.Column(db.Integer, primary_key=True)
    order_id       = db.Column(db.Integer, db.ForeignKey('orders.id'), nullable=False)
    agent_id       = db.Column(db.Integer, db.ForeignKey('delivery_agents.id'))
    branch_id      = db.Column(db.Integer, db.ForeignKey('branches.id'))
    route_plan_id  = db.Column(db.Integer, db.ForeignKey('delivery_route_plans.id'))
    assigned_time  = db.Column(db.DateTime)
    accepted_at    = db.Column(db.DateTime)
    delivered_time = db.Column(db.DateTime)
    notes          = db.Column(db.Text)
    status         = db.Column(db.String(30), default='ASSIGNED')
    qr_token       = db.Column(db.String(80), unique=True)
    qr_verified_at = db.Column(db.DateTime)
    last_status_at = db.Column(db.DateTime)
    eta_minutes    = db.Column(db.Integer)
    version        = db.Column(db.Integer, default=1, nullable=False)

    branch = db.relationship('Branch', backref='deliveries')
    __table_args__ = (
        db.Index('idx_delivery_agent', 'agent_id'),
        db.Index('idx_delivery_status', 'status'),
        db.Index('idx_delivery_order', 'order_id'),
    )


class DeliveryIssue(db.Model):
    __tablename__ = "delivery_issues"
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=False)
    branch_id = db.Column(db.Integer, db.ForeignKey("branches.id"))
    agent_id = db.Column(db.Integer, db.ForeignKey("delivery_agents.id"))
    issue_type = db.Column(db.String(40), default="OTHER", nullable=False)
    status = db.Column(db.String(20), default="open", nullable=False)
    description = db.Column(db.Text)
    resolution = db.Column(db.Text)
    notes = db.Column(db.Text)
    reported_by_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    resolved_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    order = db.relationship("Order", backref=db.backref("delivery_issues", lazy="dynamic"))
    branch = db.relationship("Branch", backref=db.backref("delivery_issues", lazy="dynamic"))
    agent = db.relationship("DeliveryAgent", backref=db.backref("delivery_issues", lazy="dynamic"))
    reported_by = db.relationship("User", foreign_keys=[reported_by_id])
    resolved_by = db.relationship("User", foreign_keys=[resolved_by_id])

    __table_args__ = (
        db.Index("idx_delivery_issue_branch_status", "branch_id", "status"),
        db.Index("idx_delivery_issue_order", "order_id"),
    )

    @property
    def type_label(self):
        return DELIVERY_ISSUE_TYPE_LABELS.get(
            self.issue_type, (self.issue_type or "OTHER").replace("_", " ").title()
        )

    @property
    def status_label(self):
        return DELIVERY_ISSUE_STATUS_LABELS.get(
            self.status, (self.status or "open").replace("_", " ").title()
        )


class DeliveryCashLedger(db.Model):
    __tablename__ = 'delivery_cash_ledger'

    id = db.Column(db.Integer, primary_key=True)
    agent_id = db.Column(db.Integer, db.ForeignKey('delivery_agents.id'), nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey('orders.id'))
    action = db.Column(db.String(40), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    previous_balance = db.Column(db.Numeric(10, 2))
    balance_after = db.Column(db.Numeric(10, 2), nullable=False)
    payment_mode = db.Column(db.String(40), default='CASH')
    recovery_method = db.Column(db.String(40))
    order_due = db.Column(db.Numeric(10, 2))
    status = db.Column(db.String(20), default='VERIFIED', nullable=False)
    transaction_ref = db.Column(db.String(64), unique=True)
    received_by = db.Column(db.String(120))
    reference = db.Column(db.String(120))
    notes = db.Column(db.Text)
    recorded_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    verified_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    verified_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    agent = db.relationship('DeliveryAgent', backref=db.backref('cash_ledger_entries', lazy='dynamic'))
    order = db.relationship('Order', backref=db.backref('delivery_cash_entries', lazy='dynamic'))
    recorder = db.relationship('User', foreign_keys=[recorded_by])
    verifier = db.relationship('User', foreign_keys=[verified_by])

    __table_args__ = (
        db.Index('idx_delivery_cash_agent_created', 'agent_id', 'created_at'),
        db.Index('idx_delivery_cash_order', 'order_id'),
        db.Index('idx_delivery_cash_action', 'action'),
        db.Index('idx_delivery_cash_status', 'status'),
    )

    @property
    def action_label(self):
        return CASH_LEDGER_ACTION_LABELS.get(
            self.action, (self.action or "").replace("_", " ").title()
        )

    @property
    def status_label(self):
        return CASH_ENTRY_STATUS_LABELS.get(
            self.status, (self.status or "VERIFIED").replace("_", " ").title()
        )
