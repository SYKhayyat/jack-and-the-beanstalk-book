"""The JSON API's free checks."""


def test_a_name_is_checked_before_anything_is_paid_for(client) -> None:
    assert client.get("/api/name-check", params={"name": "Maya"}).json() == {"issue": None}
    assert client.get("/api/name-check", params={"name": ""}).json() == {"issue": None}
    assert "insult" in client.get("/api/name-check", params={"name": "Stupid"}).json()["issue"]
