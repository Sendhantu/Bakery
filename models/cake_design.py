from clock import utcnow

from .base import db


class CakeDesign(db.Model):
    """A customer-configured custom cake.

    The unit price is computed and stored server-side at the time the design is
    created; the client-submitted price is never trusted.
    """

    __tablename__ = "cake_designs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    size_key = db.Column(db.String(40), nullable=False)
    flavour_key = db.Column(db.String(40), nullable=False)
    frosting_key = db.Column(db.String(40), nullable=False)
    design_key = db.Column(db.String(40), nullable=False)
    eggless = db.Column(db.Boolean, default=False, nullable=False)
    message = db.Column(db.String(120))
    required_date = db.Column(db.Date)
    unit_price = db.Column(db.Numeric(10, 2), nullable=False)
    currency = db.Column(db.String(8), default="INR", nullable=False)
    summary_text = db.Column(db.Text)
    status = db.Column(db.String(20), default="DRAFT", nullable=False)
    share_token = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=utcnow)

    __table_args__ = (
        db.Index("idx_cake_design_user", "user_id"),
        db.Index("uq_cake_designs_share_token", "share_token", unique=True),
    )

    def summary(self):
        if self.summary_text:
            return self.summary_text
        parts = [self.size_key, self.flavour_key, self.frosting_key, self.design_key]
        if self.eggless:
            parts.append("eggless")
        summary = " · ".join(part for part in parts if part)
        if self.message:
            summary = f"{summary} — “{self.message}”"
        return summary
