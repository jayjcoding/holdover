"""Every designed screen renders in every state of the made-up night, with working links."""

import re

import pytest
from fastapi.testclient import TestClient

from design import data
from design.__main__ import app

PAGES = ("", "/incidents", "/incidents/4", "/events", "/events?status=gave_up", "/events?q=nobody",
         "/events?page=2", "/setup", "/try", "/find?q=li.wei@example.com")  # fmt: skip


@pytest.mark.parametrize("state", data.STATES)
def test_every_page_renders_and_its_buttons_open_something(state):
    client = TestClient(app)
    for page in PAGES:
        reply = client.get(f"/{state}{page}")
        assert reply.status_code == 200, page
        ids = re.findall(r'\sid="([^"]+)"', reply.text)
        assert len(ids) == len(set(ids)), page
        assert set(re.findall(r'data-opens="([^"]+)"', reply.text)) <= set(ids), page


@pytest.mark.parametrize("state", ["during", "after", "sorted"])
def test_the_numbers_on_the_night_agree_with_each_other(state):
    night = data.build(state)
    incident = night["incidents"][0]
    storefront = night["apps"][0]
    assert incident["held"] == incident["arrived"] + incident["open"]
    assert storefront["held"] + storefront["gave_up"] == incident["open"]
    assert sum(incident["counts"].values()) == len(incident["people"])


def test_names_and_searches_are_escaped():
    page = TestClient(app).get("/after/events", params={"q": "<script>alert(1)</script>"}).text
    assert "<script>alert(1)" not in page
