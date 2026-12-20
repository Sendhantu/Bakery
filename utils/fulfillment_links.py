from flask import current_app, url_for
from itsdangerous import URLSafeSerializer


def customer_page_url(endpoint, **values):
    root = current_app.config.get("CUSTOMER_PORTAL_URL") or current_app.config.get("SITE_URL")
    if root:
        return root.rstrip("/") + url_for(endpoint, **values)
    return url_for(endpoint, _external=True, **values)


def gift_tracking_serializer():
    return URLSafeSerializer(current_app.secret_key, salt="recipient-gift-tracking")


def gift_tracking_url(order, recipient_index=None):
    token = gift_tracking_serializer().dumps([order.id, recipient_index])
    return customer_page_url("customer.gift_tracking", token=token)



def quote_serializer():
    return URLSafeSerializer(current_app.secret_key, salt="buyer-order-quote")


def quote_share_token(quote):
    return quote_serializer().dumps(quote.id)
