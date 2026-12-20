from datetime import timedelta
from decimal import Decimal

from clock import utcnow
from models import (
    Branch,
    Order,
    PurchaseOrder,
    RawMaterial,
    StockTransfer,
    User,
    Vendor,
    db,
)


def _sign_in(client, email, password):
    return client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def _make_order(customer, branch, order_number):
    return Order(
        order_number=order_number,
        user_id=customer.id,
        branch_id=branch.id,
        status="PLACED",
        subtotal=Decimal("100"),
        total=Decimal("100"),
        payment_method="CASH",
        payment_status="PENDING",
        fulfillment_type="PICKUP",
        delivery_slot="Walk-in",
        delivery_date=utcnow().date() + timedelta(days=1),
    )


def test_global_branch_selector_filters_and_persists_admin_scope(admin_client):
    with admin_client.application.app_context():
        customer = User.query.filter_by(email="customer@test.com").first()
        admin = User.query.filter_by(email="admin@bakery.com").first()
        branch_a = Branch.query.filter_by(name="Anna Nagar").first()
        branch_b = Branch(name="Branch Context Test", is_active=True)
        db.session.add(branch_b)
        db.session.flush()
        db.session.add_all(
            [
                _make_order(customer, branch_a, "CTX-ANNA-001"),
                _make_order(customer, branch_b, "CTX-TEST-001"),
                RawMaterial(
                    name="Context Flour Anna",
                    branch_id=branch_a.id,
                    unit="kg",
                    stock=Decimal("5"),
                    reorder_level=Decimal("1"),
                ),
                RawMaterial(
                    name="Context Flour Test",
                    branch_id=branch_b.id,
                    unit="kg",
                    stock=Decimal("5"),
                    reorder_level=Decimal("1"),
                ),
                StockTransfer(destination_branch_id=branch_a.id, created_by=admin.id),
                StockTransfer(destination_branch_id=branch_b.id, created_by=admin.id),
            ]
        )
        db.session.commit()
        branch_b_id = branch_b.id
        transfer_numbers = [
            transfer.transfer_number
            for transfer in StockTransfer.query.order_by(StockTransfer.id.asc()).all()[-2:]
        ]
        assert admin.admin_tier == "owner"

    _sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    all_branches = admin_client.get("/admin/orders")
    assert all_branches.status_code == 200
    assert b"CTX-ANNA-001" in all_branches.data
    assert b"CTX-TEST-001" in all_branches.data
    assert b"data-admin-branch-selector" in all_branches.data
    assert b"Branch Context Test" in all_branches.data

    selected = admin_client.post(
        "/admin/branch-context",
        data={"branch_id": str(branch_b_id)},
    )
    assert selected.status_code == 200
    assert selected.json["selected_branch_name"] == "Branch Context Test"

    branch_view = admin_client.get("/admin/orders")
    assert branch_view.status_code == 200
    assert b"CTX-TEST-001" in branch_view.data
    assert b"CTX-ANNA-001" not in branch_view.data
    assert b"Branch Context Test" in branch_view.data

    with admin_client.session_transaction() as browser_session:
        assert browser_session["admin_selected_branch_id"] == branch_b_id

    with admin_client.application.test_request_context("/admin/raw-materials"):
        from flask import g

        g.admin_branch_context_ready = True
        g.admin_branch_scope_global = True
        g.admin_branch_scope_all = False
        g.admin_branch_scope_id = branch_b_id
        db.session.remove()
        materials = RawMaterial.query.filter(
            RawMaterial.name.in_(["Context Flour Anna", "Context Flour Test"])
        ).all()
        assert [row.name for row in materials] == ["Context Flour Test"]
        transfers = StockTransfer.query.filter(
            StockTransfer.transfer_number.in_(transfer_numbers)
        ).all()
        assert len(transfers) == 1
        assert transfers[0].destination_branch_id == branch_b_id
        db.session.remove()

    aggregate = admin_client.post("/admin/branch-context", data={"branch_id": "all"})
    assert aggregate.status_code == 200
    aggregate_view = admin_client.get("/admin/orders")
    assert b"CTX-ANNA-001" in aggregate_view.data
    assert b"CTX-TEST-001" in aggregate_view.data


def test_branch_scoped_staff_cannot_change_global_branch_context(admin_client):
    with admin_client.application.app_context():
        branch = Branch(name="Branch Context Staff", is_active=True)
        db.session.add(branch)
        db.session.flush()
        staff = User(
            name="Branch Context Manager",
            email="branch-context-manager@test.com",
            role="branch_manager",
            admin_tier="manager",
            branch_id=branch.id,
            is_active=True,
        )
        staff.set_password("BranchPass1")
        db.session.add(staff)
        db.session.commit()
        branch_id = branch.id

    _sign_in(admin_client, "branch-context-manager@test.com", "BranchPass1")
    response = admin_client.post(
        "/admin/branch-context",
        data={"branch_id": str(branch_id)},
    )
    assert response.status_code == 403


def test_new_branch_tagged_records_inherit_the_selected_admin_branch(admin_client):
    with admin_client.application.app_context():
        branch = Branch(name="Branch Context Writes", is_active=True)
        db.session.add(branch)
        db.session.commit()
        branch_id = branch.id
        admin_id = User.query.filter_by(email="admin@bakery.com").first().id

    _sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    assert admin_client.post(
        "/admin/branch-context", data={"branch_id": str(branch_id)}
    ).status_code == 200

    with admin_client.application.test_request_context("/admin/orders"):
        from flask import g

        g.admin_branch_context_ready = True
        g.admin_branch_scope_global = True
        g.admin_branch_scope_all = False
        g.admin_branch_scope_id = branch_id
        row = RawMaterial(
            name="Selected Branch Flour",
            unit="kg",
            stock=Decimal("4"),
            reorder_level=Decimal("1"),
        )
        db.session.add(row)
        vendor = Vendor(name="Selected Branch PO Vendor")
        db.session.add(vendor)
        db.session.flush()
        purchase_order = PurchaseOrder(vendor_id=vendor.id, created_by=admin_id)
        db.session.add(purchase_order)
        db.session.flush()
        assert row.branch_id == branch_id
        assert purchase_order.branch_id == branch_id
        db.session.rollback()
