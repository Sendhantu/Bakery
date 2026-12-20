import re

from models import LoyaltyLedger, User, db


def sign_in(test_client, email="customer@test.com", password="customer123"):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def _customer_id(app):
    with app.app_context():
        return User.query.filter_by(email="customer@test.com").first().id


def _ledger_points(app, reason=None, order_id=None):
    with app.app_context():
        query = LoyaltyLedger.query.filter_by(
            user_id=_customer_id(app),
        )
        if reason is not None:
            query = query.filter_by(reason=reason)
        if order_id is not None:
            query = query.filter_by(order_id=order_id)
        return query.all()


def _current_balance(app):
    with app.app_context():
        return db.session.get(User, _customer_id(app)).loyalty_points


def _redeem_token(response):
    match = re.search(rb'name="redeem_token" value="([^"]+)"', response.data)
    return match.group(1).decode() if match else None


def test_loyalty_page_requires_login(client):
    response = client.get("/loyalty", follow_redirects=False)
    assert response.status_code == 302
    assert "/auth/login" in response.headers["Location"]


def test_loyalty_page_renders_overview_and_rules(app, client):
    sign_in(client)
    with app.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        db.session.add(
            LoyaltyLedger(
                user_id=customer.id, points=120, reason="manual_adjustment"
            )
        )
        db.session.commit()

    response = client.get("/loyalty")
    assert response.status_code == 200
    body = response.data
    assert b"My Loyalty Rewards" in body
    assert b"Earn points with every order and redeem them for rewards." in body
    assert b"Available Points" in body
    assert b"Rewards Tier" in body
    assert b"Redemption Value" in body
    assert b"How to Earn Points" in body
    assert b"Redeem Your Points" in body
    assert b"Loyalty Transaction History" in body


def test_loyalty_page_section_order_and_shared_summary_cards(app, client):
    sign_in(client)
    response = client.get("/loyalty")
    assert response.status_code == 200
    body = response.data
    index_summary = body.index(b"Available Points")
    index_redeem = body.index(b"Redeem Your Points")
    index_history = body.index(b"Loyalty Transaction History")
    index_earn = body.index(b"How to Earn Points")
    assert index_summary < index_redeem < index_history < index_earn
    assert body.count(b"loyalty-summary-card") == 3


def test_loyalty_page_shows_empty_state_without_transactions(app, client):
    sign_in(client)
    response = client.get("/loyalty")
    assert response.status_code == 200
    assert b"No loyalty transactions yet" in response.data


def test_profile_loyalty_summary_links_to_loyalty_page(client):
    sign_in(client)
    response = client.get("/auth/profile")
    assert response.status_code == 200
    assert b"View Loyalty Points" in response.data
    assert b'href="/loyalty"' in response.data


def test_redeem_reward_updates_balance_and_history(app, client):
    sign_in(client)
    with app.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        db.session.add(
            LoyaltyLedger(
                user_id=customer.id, points=100, reason="manual_adjustment"
            )
        )
        db.session.commit()

    page = client.get("/loyalty")
    token = _redeem_token(page)
    assert token is not None

    response = client.post(
        "/loyalty/redeem",
        data={"csrf_token": "", "redeem_token": token, "points": "50"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Redeemed 50 points" in response.data
    assert _current_balance(app) == 50

    rewards = _ledger_points(app, reason="reward_redeemed:50")
    assert len(rewards) == 1
    assert rewards[0].points == -50


def test_redeem_reward_blocks_insufficient_points(app, client):
    sign_in(client)
    with app.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        db.session.add(
            LoyaltyLedger(
                user_id=customer.id, points=100, reason="manual_adjustment"
            )
        )
        db.session.commit()

    page = client.get("/loyalty")
    token = _redeem_token(page)
    assert token is not None

    response = client.post(
        "/loyalty/redeem",
        data={"redeem_token": token, "points": "500"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Not enough loyalty points" in response.data
    assert _current_balance(app) == 100
    assert _ledger_points(app, reason="reward_redeemed:500") == []


def test_redeem_reward_blocks_duplicate_submission(app, client):
    sign_in(client)
    with app.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        db.session.add(
            LoyaltyLedger(
                user_id=customer.id, points=100, reason="manual_adjustment"
            )
        )
        db.session.commit()

    page = client.get("/loyalty")
    token = _redeem_token(page)

    first = client.post(
        "/loyalty/redeem",
        data={"redeem_token": token, "points": "50"},
        follow_redirects=True,
    )
    second = client.post(
        "/loyalty/redeem",
        data={"redeem_token": token, "points": "50"},
        follow_redirects=True,
    )

    assert b"Redeemed 50 points" in first.data
    assert b"already processed" in second.data
    assert _current_balance(app) == 50
    assert len(_ledger_points(app, reason="reward_redeemed:50")) == 1


def test_loyalty_service_redeem_reward_validates_per_user(app, db_session):
    with app.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        db.session.add(
            LoyaltyLedger(
                user_id=customer.id, points=100, reason="manual_adjustment"
            )
        )
        db.session.commit()

        from bootstrap import get_container

        service = get_container().loyalty_service
        result = service.redeem_reward(customer.id, 50)
        db.session.commit()
        assert result["points"] == 50
        assert result["value"] == 50
        assert db.session.get(User, customer.id).loyalty_points == 50
