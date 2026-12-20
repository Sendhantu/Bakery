import os, tempfile
from datetime import timedelta
from decimal import Decimal
db_fd, db_path = tempfile.mkstemp(suffix='.db')
os.close(db_fd)
os.environ['DATABASE_URL'] = f'sqlite:///{db_path}'
from app import create_app, seed_data
from models import safe_create_all, db, Order, User
from clock import utcnow
app = create_app('testing', portal_role='admin')
with app.app_context():
    safe_create_all(app); seed_data(app)
    u = User.query.filter_by(email='customer@test.com').first()
    order = Order(order_number=Order.generate_order_number(), user_id=u.id, status='PLACED', payment_status='PENDING', subtotal=Decimal('250'), total=Decimal('250'), address_line1='12', city='C', pincode='641002', phone='9999999999', delivery_slot='09:00-11:00', delivery_date=utcnow().date()+timedelta(days=1), placed_at=utcnow())
    db.session.add(order); db.session.commit(); oid = order.id
adm = app.test_client()
adm.post('/auth/login', data={'email':'admin@bakery.com','password':'Admin@bakery'}, follow_redirects=False)
adm.post(f'/admin/orders/{oid}/update-status', data={'status':'CONFIRMED','customer_note':'Cake baking confirmed!','internal_note':'Do extra icing'}, follow_redirects=True)
adm.post(f'/admin/orders/{oid}/update-status', data={'status':'BAKING','customer_note':'Now baking in oven'}, follow_redirects=True)
app_cust = create_app('testing', portal_role='customer')
with app_cust.app_context(): safe_create_all(app_cust)
c = app_cust.test_client()
c.post('/auth/login', data={'email':'customer@test.com','password':'customer123'}, follow_redirects=False)
r = c.get(f'/orders/{oid}')
d = r.data.decode('utf-8','ignore')
assert 'Now baking in oven' in d
assert 'Cake baking confirmed' in d
assert 'Do extra icing' not in d
print('OK')
os.unlink(db_path)
