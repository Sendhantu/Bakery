import os, tempfile
from datetime import timedelta
from decimal import Decimal
db_fd, db_path = tempfile.mkstemp(suffix='.db')
os.close(db_fd)
os.environ['DATABASE_URL'] = f'sqlite:///{db_path}'
from app import create_app, seed_data
from models import safe_create_all, db, Order, User
from clock import utcnow
app = create_app('testing', portal_role='customer')
with app.app_context():
    safe_create_all(app); seed_data(app)
    u = User.query.filter_by(email='customer@test.com').first()
    order = Order(order_number=Order.generate_order_number(), user_id=u.id, status='PLACED', payment_status='PENDING', subtotal=Decimal('250'), total=Decimal('250'), address_line1='12', city='C', pincode='641002', phone='9999999999', delivery_slot='09:00-11:00', delivery_date=utcnow().date()+timedelta(days=1), placed_at=utcnow(), gst_rate=5.0)
    db.session.add(order); db.session.commit(); oid = order.id
c = app.test_client()
c.post('/auth/login', data={'email':'customer@test.com','password':'customer123'}, follow_redirects=False)
r = c.get(f'/orders/{oid}')
d = r.data.decode('utf-8','ignore')
# check
assert 'CGST (2.5%)' in d
assert 'SGST (2.5%)' in d
print('OK')
os.unlink(db_path)
