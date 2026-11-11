import sys
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8')

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from fastapi.testclient import TestClient
from app import app

client = TestClient(app)

def test_endpoints():
    print("Testing GET / ...")
    r = client.get("/")
    assert r.status_code == 200, f"Root failed: {r.status_code}"
    print("✓ Root OK (HTML returned)")

    print("Testing GET /api/spots ...")
    r = client.get("/api/spots")
    assert r.status_code == 200, f"Spots failed: {r.status_code}"
    spots = r.json()
    assert len(spots) >= 5, "Expected at least 5 spots"
    print(f"✓ Spots OK (found {len(spots)} spots)")

    print("Testing GET /api/spots/polyana/current ...")
    r = client.get("/api/spots/polyana/current")
    assert r.status_code == 200, f"Current failed: {r.status_code}"
    data = r.json()
    print(f"✓ Current OK: wind_avg={data.get('wind_avg')} m/s, gust={data.get('wind_max')} m/s, dir={data.get('wind_dir')}°")

    print("Testing GET /api/spots/polyana/forecast ...")
    r = client.get("/api/spots/polyana/forecast")
    assert r.status_code == 200, f"Forecast failed: {r.status_code}"
    forecast = r.json()
    assert len(forecast) > 0, "Forecast should have rows"
    first = forecast[0]
    print(f"✓ Forecast OK: {len(forecast)} hours available. First hour: {first['target_time']} speed={first['consensus']['wind_speed']} m/s")

    print("Testing GET /api/spots/polyana/history ...")
    r = client.get("/api/spots/polyana/history?hours=24")
    assert r.status_code == 200, f"History failed: {r.status_code}"
    hist = r.json()
    print(f"✓ History OK: {len(hist)} points for last 24h")

    print("Testing GET /api/spots/polyana/accuracy ...")
    r = client.get("/api/spots/polyana/accuracy?days=3")
    assert r.status_code == 200, f"Accuracy failed: {r.status_code}"
    acc = r.json()
    print(f"✓ Accuracy OK: evaluated {acc.get('evaluated_hours')} hours, {len(acc.get('rankings', []))} models ranked")

    print("Testing GET /api/spots/polyana/chart/forecast.png ...")
    r = client.get("/api/spots/polyana/chart/forecast.png")
    assert r.status_code == 200, f"Forecast PNG failed: {r.status_code}"
    assert r.headers["content-type"] == "image/png"
    print(f"✓ Forecast PNG OK: size={len(r.content)} bytes")

    print("Testing GET /api/spots/polyana/chart/history.png ...")
    r = client.get("/api/spots/polyana/chart/history.png")
    assert r.status_code == 200, f"History PNG failed: {r.status_code}"
    assert r.headers["content-type"] == "image/png"
    print(f"✓ History PNG OK: size={len(r.content)} bytes")

    print("\nALL ENDPOINTS AND SERVICES VERIFIED 100% SUCCESSFULLY!")

if __name__ == "__main__":
    test_endpoints()
