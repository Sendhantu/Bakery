import json
from datetime import datetime
from clock import utcnow
from .base import db

class Message(db.Model):
    __tablename__ = 'messages'
    id          = db.Column(db.Integer, primary_key=True)
    sender_id   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    receiver_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    order_id    = db.Column(db.Integer, db.ForeignKey('orders.id'))
    message_type = db.Column(db.String(40), default='text', nullable=False)
    metadata_json = db.Column(db.Text)
    content     = db.Column(db.Text, nullable=False)
    is_read     = db.Column(db.Boolean, default=False)
    sent_at     = db.Column(db.DateTime, default=utcnow)
    receiver    = db.relationship('User', foreign_keys=[receiver_id])

    @property
    def metadata_payload(self):
        if not self.metadata_json:
            return {}
        try:
            payload = json.loads(self.metadata_json)
        except (TypeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}


class Notification(db.Model):
    __tablename__ = 'notifications'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    title      = db.Column(db.String(200))
    message    = db.Column(db.Text)
    type       = db.Column(db.String(50))
    priority   = db.Column(db.String(20), default='normal')
    channel    = db.Column(db.String(20), default='in_app')
    is_read    = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    link       = db.Column(db.String(255))

    __table_args__ = (
        db.Index('idx_notifications_user_id', 'user_id'),
        db.Index('idx_notifications_user_read', 'user_id', 'is_read', 'created_at'),
    )


# ─────────────────────────────────────────
# EMAIL LOG  — tracks all sent emails
# ─────────────────────────────────────────
class EmailLog(db.Model):
    __tablename__ = 'email_log'
    id         = db.Column(db.Integer, primary_key=True)
    to_email   = db.Column(db.String(120), nullable=False)
    subject    = db.Column(db.String(200))
    body_key   = db.Column(db.String(50))   # e.g. 'order_placed', 'status_update'
    status     = db.Column(db.String(20), default='sent')   # sent / failed
    error      = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=utcnow)
