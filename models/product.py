from datetime import datetime
from functools import lru_cache
import json
from pathlib import Path

from clock import utcnow
from .base import db

PRODUCT_FALLBACK_IMAGES = {
    'cakes':    'https://images.unsplash.com/photo-1548865164-1f50430ddd6f?auto=format&fit=crop&w=1200&q=80',
    'pastries': 'https://images.unsplash.com/photo-1758797957671-20943209f1f5?auto=format&fit=crop&w=1200&q=80',
    'cookies':  'https://images.unsplash.com/photo-1639678114429-a915fdb55000?auto=format&fit=crop&w=1200&q=80',
    'breads':   'https://images.unsplash.com/photo-1562099870-a3c3f2f3b44d?auto=format&fit=crop&w=1200&q=80',
    'cupcakes': 'https://images.unsplash.com/photo-1486427944299-d1955d23e34d?auto=format&fit=crop&w=1200&q=80',
    'party add-ons': 'https://images.unsplash.com/photo-1513151233558-d860c5398176?auto=format&fit=crop&w=1200&q=80',
}

CATEGORY_PHOTO_PRODUCTS = {
    'cakes': 'Classic Chocolate Cake',
    'pies': 'Classic Apple Pie',
    'party add-ons': 'Birthday Party Hat Set',
}


@lru_cache(maxsize=1)
def _catalogue_photo_replacements():
    catalogue_path = Path(__file__).resolve().parents[1] / 'data' / 'products.json'
    with catalogue_path.open(encoding='utf-8') as catalogue:
        return {
            product['name']: (product['legacy_image'].partition('?')[0], product['image'])
            for product in json.load(catalogue)
            if product.get('legacy_image')
        }


def _product_photo_url(image):
    from flask import url_for

    if image.startswith(('http://', 'https://')):
        return image
    return url_for('static', filename=f'images/products/{image}')


PRODUCT_IMAGE_FIT_CHOICES = [
    ('cover', 'Fill frame'),
    ('contain', 'Fit whole image'),
]
PRODUCT_IMAGE_FIT_VALUES = {value for value, _label in PRODUCT_IMAGE_FIT_CHOICES}

PRODUCT_IMAGE_POSITION_CHOICES = [
    ('center', 'Center'),
    ('top', 'Top'),
    ('bottom', 'Bottom'),
    ('left', 'Left'),
    ('right', 'Right'),
]
PRODUCT_IMAGE_POSITION_VALUES = {
    value for value, _label in PRODUCT_IMAGE_POSITION_CHOICES
}
PRODUCT_IMAGE_POSITION_CSS = {
    'center': 'center center',
    'top': 'center top',
    'bottom': 'center bottom',
    'left': 'left center',
    'right': 'right center',
}

PRODUCT_SOURCE_CENTRAL_KITCHEN = "CENTRAL_KITCHEN"
PRODUCT_SOURCE_BRANCH = "BRANCH"
PRODUCT_SOURCE_CHOICES = [
    (PRODUCT_SOURCE_CENTRAL_KITCHEN, "Central kitchen"),
    (PRODUCT_SOURCE_BRANCH, "Branch made"),
]
PRODUCT_SOURCE_VALUES = {value for value, _label in PRODUCT_SOURCE_CHOICES}

class Category(db.Model):
    __tablename__ = 'categories'
    id       = db.Column(db.Integer, primary_key=True)
    name     = db.Column(db.String(100), nullable=False, unique=True)
    icon     = db.Column(db.String(50), default='🎂')
    image    = db.Column(db.String(512))
    image_url = db.Column(db.String(512))
    products = db.relationship('Product', backref='category', lazy='dynamic')

    @property
    def image_src(self):
        from flask import url_for
        if self.image_url:
            return self.image_url
        if self.image and self.image.startswith(('http://', 'https://')):
            return self.image
        if self.image:
            return url_for('static', filename=f'images/categories/{self.image}')
        return self.fallback_image_src

    @property
    def fallback_image_src(self):
        category_name = (self.name or '').lower()
        representative = CATEGORY_PHOTO_PRODUCTS.get(category_name)
        replacement = _catalogue_photo_replacements().get(representative)
        if replacement:
            return _product_photo_url(replacement[1])
        return PRODUCT_FALLBACK_IMAGES.get(category_name, PRODUCT_FALLBACK_IMAGES['cakes'])


class Product(db.Model):
    __tablename__ = 'products'
    id            = db.Column(db.Integer, primary_key=True)
    name          = db.Column(db.String(200), nullable=False)
    description   = db.Column(db.Text)
    ingredients   = db.Column(db.Text)
    special_ingredient = db.Column(db.String(255))
    preparation   = db.Column(db.Text)
    base_price    = db.Column(db.Numeric(10, 2), nullable=False)
    image         = db.Column(db.String(255), default='default-product.jpg')
    image_url     = db.Column(db.String(512))
    image_fit     = db.Column(db.String(20), default='cover')
    image_position = db.Column(db.String(20), default='center')
    category_id   = db.Column(db.Integer, db.ForeignKey('categories.id'))
    is_eggless    = db.Column(db.Boolean, default=False)
    is_active     = db.Column(db.Boolean, default=True)
    is_featured   = db.Column(db.Boolean, default=False)
    preorder_required = db.Column(db.Boolean, default=False)
    minimum_notice_hours = db.Column(db.Integer, default=24)
    occasion_tags = db.Column(db.String(300))
    shelf_life_hours = db.Column(db.Integer, default=24)
    publish_on = db.Column(db.Date)
    retire_on = db.Column(db.Date)
    seasonal_price = db.Column(db.Numeric(10, 2))
    seasonal_from = db.Column(db.Date)
    seasonal_until = db.Column(db.Date)
    production_effort = db.Column(db.Integer)
    pickup_holding_instructions = db.Column(db.Text)
    care_instructions = db.Column(db.JSON)
    personalization_enabled = db.Column(db.Boolean)
    pastry_box_flavour = db.Column(db.Boolean)
    bulk_gift_box = db.Column(db.Boolean)
    production_source = db.Column(
        db.String(30),
        default=PRODUCT_SOURCE_CENTRAL_KITCHEN,
        nullable=False,
    )
    version = db.Column(db.Integer, default=1, nullable=False)
    created_at    = db.Column(db.DateTime, default=utcnow)

    @property
    def accepts_cake_message(self):
        if self.personalization_enabled is not None:
            return self.personalization_enabled
        category = self.category.name.lower() if self.category else ""
        return "cake" in category and "cupcake" not in category

    variants     = db.relationship('ProductVariant', backref='product', lazy='dynamic', cascade='all, delete-orphan')
    cart_items   = db.relationship('Cart', backref='product', lazy='dynamic')
    wish_items   = db.relationship('Wishlist', backref='product', lazy='dynamic')
    reviews      = db.relationship('Review', backref='product', lazy='dynamic')
    order_items  = db.relationship('OrderItem', backref='product', lazy='dynamic')
    recipe_items = db.relationship('ProductMaterial', backref='product', lazy='dynamic', cascade='all, delete-orphan')

    __table_args__ = (
        db.Index('idx_product_active_category', 'is_active', 'category_id'),
        db.Index('idx_product_is_featured', 'is_featured'),
    )

    @property
    def avg_rating(self):
        cached = getattr(self, '_avg_rating_cache', None)
        if cached is not None:
            return cached
        reviews = self.reviews.all()
        if not reviews:
            return 0
        return round(sum(r.rating for r in reviews) / len(reviews), 1)

    @property
    def review_count(self):
        cached = getattr(self, '_review_count_cache', None)
        if cached is not None:
            return cached
        return self.reviews.count()

    @property
    def total_stock(self):
        cached = getattr(self, '_total_stock_cache', None)
        if cached is not None:
            return cached
        return sum(v.stock for v in self.variants.all()) or 0

    @property
    def stock_status(self):
        total = self.total_stock
        if total == 0: return 'out_of_stock'
        if total <= 5: return 'few_left'
        return 'in_stock'

    @property
    def egg_status_label(self):
        return 'Eggless' if self.is_eggless else 'Contains Egg'

    @property
    def default_variant_id(self):
        cached = getattr(self, '_default_variant_id_cache', None)
        if cached is not None:
            return cached
        variant = self.variants.order_by(ProductVariant.id.asc()).first()
        return variant.id if variant else None

    @property
    def image_src(self):
        replacement = _catalogue_photo_replacements().get(self.name)
        configured_image = self.image_url or self.image
        # Existing seeded rows may still store the original Unsplash photo.
        if replacement and configured_image and configured_image.partition('?')[0] == replacement[0]:
            return _product_photo_url(replacement[1])
        if self.image_url:
            return self.image_url
        if not self.image or self.image == 'default-product.jpg':
            return self.fallback_image_src
        return _product_photo_url(self.image)

    @property
    def fallback_image_src(self):
        replacement = _catalogue_photo_replacements().get(self.name)
        return _product_photo_url(replacement[1] if replacement else 'photo-unavailable.svg')

    @property
    def image_object_fit(self):
        if self.image_fit in PRODUCT_IMAGE_FIT_VALUES:
            return self.image_fit
        return 'cover'

    @property
    def image_object_position(self):
        return PRODUCT_IMAGE_POSITION_CSS.get(self.image_position, 'center center')

    @property
    def current_price(self):
        try:
            from flask import current_app

            if current_app:
                from bootstrap import get_container

                return get_container().pricing_service.resolve_product_price(self)["price"]
        except Exception:
            return self.base_price
        return self.base_price


class ProductVariant(db.Model):
    __tablename__ = 'product_variants'
    id         = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    branch_id  = db.Column(db.Integer, db.ForeignKey('branches.id'))
    name       = db.Column(db.String(100), nullable=False)
    price      = db.Column(db.Numeric(10, 2), nullable=False)
    stock      = db.Column(db.Integer, default=0)
    servings_min = db.Column(db.Integer)
    servings_max = db.Column(db.Integer)
    sku        = db.Column(db.String(100))
    barcode    = db.Column(db.String(100), unique=True)
    version    = db.Column(db.Integer, default=1, nullable=False)

    branch = db.relationship('Branch', backref='product_variants')

    @property
    def current_price(self):
        try:
            from flask import current_app

            if current_app:
                from bootstrap import get_container

                return get_container().pricing_service.resolve_product_price(
                    self.product,
                    self,
                )["price"]
        except Exception:
            return self.price
        return self.price


class Review(db.Model):
    __tablename__ = 'reviews'
    id         = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    rating     = db.Column(db.Integer, nullable=False)
    comment    = db.Column(db.Text)
    admin_reply = db.Column(db.Text)
    admin_reply_at = db.Column(db.DateTime)
    photo_url = db.Column(db.String(512))
    photo_ordered_size = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=utcnow)


class RestockRequest(db.Model):
    __tablename__ = "restock_requests"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    variant_id = db.Column(db.Integer, db.ForeignKey("product_variants.id", ondelete="CASCADE"), primary_key=True)
