"""The screens still in the design preview render in every state of the made-up night."""

import re

import pytest
from fastapi.testclient import TestClient

from design import data
from design.__main__ import app

PAGES = ("", "/incidents", "/incidents/4", "/incidents/99")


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
