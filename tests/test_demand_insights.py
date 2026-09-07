from types import SimpleNamespace
from datetime import timedelta

from clock import utcnow
from models import LocalEvent, WeatherSnapshot, cache, db
from services.demand_service import DemandService
from services.weather_service import WeatherService


def sign_in(test_client, email, password):
    return test_client.post(
        "/auth/login",
        data={"email": email, "password": password},
        follow_redirects=False,
    )


def test_demand_insights_page_gracefully_handles_missing_weather_key(admin_client):
    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    with admin_client.application.app_context():
        cache.delete("weather:openweather:forecast")

    response = admin_client.get("/admin/demand-insights")

    assert response.status_code == 200
    assert b"Demand Insights" in response.data
    assert b"Plan production using sales history, weather and local events." in response.data
    assert b"Sales History" in response.data
    assert b"Data Readiness" in response.data
    assert b"0 / 21 days" in response.data
    assert b"Weather integration not configured" in response.data
    assert b"Add OPENWEATHER_API_KEY to enable forecast-based demand planning." in response.data
    assert b"Set OPENWEATHER_API_KEY" not in response.data
    assert b"No quantified demand forecast yet" in response.data
    assert b"Not enough historical sales data is available for a quantified demand forecast." in response.data
    assert b"Local Events" in response.data
    assert b"Prep Advisories" in response.data
    assert b"Rule-based insight" in response.data
    assert b'data-toggle-target="#add-local-event-form"' in response.data
    assert b'id="add-local-event-form" class="card demand-event-form hidden"' in response.data
    assert b'data-demand-advisory' in response.data
    assert b'data-demand-ack' in response.data
    assert b'data-demand-count' in response.data
    assert b'data-demand-empty' in response.data
    assert b'href="/admin/triage"' in response.data


def test_admin_can_add_local_event_for_demand_insights(admin_client):
    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    event_date = utcnow().date() + timedelta(days=2)

    response = admin_client.post(
        "/admin/demand-insights/events",
        data={
            "name": "College Fest",
            "event_date": event_date.isoformat(),
            "expected_impact": "high",
            "notes": "Expected evening footfall.",
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b"College Fest" in response.data
    with admin_client.application.app_context():
        event = LocalEvent.query.filter_by(name="College Fest").first()
        assert event is not None
        assert event.expected_impact == "high"


def test_admin_can_edit_and_delete_local_event_for_demand_insights(admin_client):
    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    event_date = utcnow().date() + timedelta(days=1)
    with admin_client.application.app_context():
        event = LocalEvent(
            name="Old Fair",
            event_date=event_date,
            expected_impact="low",
            notes="Before update.",
        )
        db.session.add(event)
        db.session.commit()
        event_id = event.id

    edit_response = admin_client.post(
        "/admin/demand-insights/events",
        data={
            "event_id": event_id,
            "name": "Updated Fair",
            "event_date": event_date.isoformat(),
            "expected_impact": "medium",
            "notes": "Updated notes.",
        },
        follow_redirects=True,
    )

    assert edit_response.status_code == 200
    assert b"Updated Fair" in edit_response.data
    assert b"Edit" in edit_response.data
    assert b"Delete" in edit_response.data
    with admin_client.application.app_context():
        event = db.session.get(LocalEvent, event_id)
        assert event.name == "Updated Fair"
        assert event.expected_impact == "medium"

    delete_response = admin_client.post(
        f"/admin/demand-insights/events/{event_id}/delete",
        follow_redirects=True,
    )

    assert delete_response.status_code == 200
    with admin_client.application.app_context():
        assert db.session.get(LocalEvent, event_id) is None


def test_demand_insights_renders_forecast_and_stock_risk_actions(admin_client, monkeypatch):
    sign_in(admin_client, "admin@bakery.com", "Admin@bakery")
    today = utcnow().date()

    payload = {
        "generated_at": utcnow(),
        "forecast": {
            "status": "ok",
            "message": "",
            "source": "openweathermap",
            "location_label": "Coimbatore,IN",
            "daily": [
                {
                    "date": today.isoformat(),
                    "description": "clear sky",
                    "condition": "Clear",
                    "temp_max_c": 36,
                    "precipitation_probability": 0.2,
                }
            ],
        },
        "upcoming_events": [
            SimpleNamespace(
                id=101,
                name="School Fest",
                event_date=today + timedelta(days=1),
                expected_impact="high",
                notes="Lunch rush.",
            )
        ],
        "recent_events": [
            SimpleNamespace(
                id=102,
                name="Market Day",
                event_date=today - timedelta(days=2),
                expected_impact="medium",
                notes=None,
            )
        ],
        "history": {
            "sales_days": 24,
            "weather_snapshot_days": 5,
            "local_event_days": 4,
            "sales_history_sufficient": True,
            "weather_history_sufficient": True,
            "message": "Sales, weather, and local-event history are sufficient.",
        },
        "correlations": {},
        "advisories": [
            {
                "id": "hot-test",
                "type": "weather",
                "title": "Hot day forecast for today",
                "confidence": "medium",
                "summary": "Higher cold dessert demand expected.",
                "actions": ["Review prep for Mango Mousse: target about 8 units."],
                "stock_risks": [
                    {
                        "material_name": "Cream",
                        "unit": "kg",
                        "current_stock": 3,
                        "required_for_suggestion": 4,
                    }
                ],
            }
        ],
        "narrative": {"available": True, "source": "ollama", "text": "Higher demand expected."},
        "config": {
            "hot_day_threshold_c": 35.0,
            "min_history_days": 21,
            "min_matching_days": 3,
        },
    }

    class FakeDemandService:
        def dashboard_payload(self):
            return payload

    monkeypatch.setattr(
        "routes.admin.get_container",
        lambda: SimpleNamespace(demand_service=FakeDemandService()),
    )

    response = admin_client.get("/admin/demand-insights")

    assert response.status_code == 200
    assert b"24 / 21 days" in response.data
    assert b"Connected" in response.data
    assert b"1 upcoming" in response.data
    assert b"AI-assisted insight" in response.data
    assert b"Higher cold dessert demand expected." in response.data
    assert b"Review Raw Materials" in response.data
    assert b'href="/admin/raw-materials"' in response.data
    assert b"TODAY" in response.data
    assert b"36.0&deg;C" in response.data
    assert b"Rain 20%" in response.data
    assert b"School Fest" in response.data
    assert b"Upcoming Events" in response.data
    assert b"Recent Events" in response.data


def test_weather_service_caches_and_stores_daily_snapshots(admin_app, monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            base = int(utcnow().timestamp())
            return {
                "city": {"name": "Coimbatore", "country": "IN"},
                "list": [
                    {
                        "dt": base,
                        "main": {"temp": 36, "humidity": 60},
                        "weather": [{"main": "Clear", "description": "clear sky"}],
                        "pop": 0.1,
                    },
                    {
                        "dt": base + 3 * 60 * 60,
                        "main": {"temp": 38, "humidity": 56},
                        "weather": [{"main": "Clear", "description": "clear sky"}],
                        "pop": 0.0,
                    },
                ],
            }

    calls = {"count": 0}

    def fake_get(*args, **kwargs):
        calls["count"] += 1
        return FakeResponse()

    monkeypatch.setattr("services.weather_service.requests.get", fake_get)
    admin_app.config["OPENWEATHER_API_KEY"] = "test-key"

    with admin_app.app_context():
        cache.delete("weather:openweather:forecast")
        first = WeatherService(admin_app.config).get_forecast()
        second = WeatherService(admin_app.config).get_forecast()

        assert first["status"] == "ok"
        assert second["status"] == "ok"
        assert calls["count"] == 1
        assert WeatherSnapshot.query.count() == 1


def test_demand_service_marks_hot_weather_correlation_insufficient(admin_app):
    with admin_app.app_context():
        payload = DemandService(admin_app.config).dashboard_payload()
        correlation = payload["correlations"]["hot_day_cold_desserts"]

        assert correlation["status"] == "insufficient"
        assert "need at least" in correlation["message"]
        assert payload["narrative"]["source"] == "deterministic"
