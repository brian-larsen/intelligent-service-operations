import os

import pytest
from playwright.sync_api import Page, expect, sync_playwright

URL = os.getenv("TICKET_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Set TICKET_URL to the running Compose API")


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch()
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    tab = browser.new_page(viewport={"width": 360, "height": 800})
    tab.goto(URL)
    yield tab
    tab.close()


def submit(page: Page, category="", priority=""):
    page.get_by_label("Title").fill("Charged twice")
    page.get_by_label("Description").fill("Affects all customers")
    page.get_by_label("Suggested Category").select_option(category)
    page.get_by_label("Suggested Priority").select_option(priority)
    page.get_by_role("button", name="Submit Ticket").press("Enter")


@pytest.mark.parametrize("category,priority", [("", ""), ("bug", "low")])
def test_worker_classifies_ticket(page, category, priority):
    submit(page, category, priority)
    for attempt in range(2):
        if attempt:
            page.reload()
        expect(page.get_by_role("row", name="Category").locator("th, td")).to_have_text(
            ["Category", category or "None", "billing"]
        )
        expect(page.get_by_role("row", name="Priority").locator("th, td")).to_have_text(
            ["Priority", priority or "None", "urgent"]
        )
        expect(page.get_by_label("Title")).to_have_value("Charged twice")
        expect(page.get_by_label("Title")).to_be_disabled()
    page.get_by_text("Submit Another Ticket").click()
    page.reload()
    expect(page.get_by_label("Title")).to_have_value("")
    expect(page.get_by_label("Title")).to_be_enabled()


@pytest.mark.parametrize("category,priority", [("security", ""), ("", "low")])
def test_validation_and_unconfirmed_creation(page, category, priority):
    requests = []

    def create(route):
        requests.append(route)
        if len(requests) > 1:
            route.abort()

    page.route("**/tickets", create)
    page.get_by_label("Title").fill("   ")
    page.get_by_label("Description").fill("Keep this")
    page.get_by_text("Submit Ticket").click()
    expect(page.get_by_text("Enter a title.")).to_be_visible()
    submit(page, category, priority)
    for control in page.locator("input, textarea, select, form button").all():
        expect(control).to_be_disabled()
    page.keyboard.press("Enter")
    assert len(requests) == 1
    assert requests[0].request.post_data_json == {
        "title": "Charged twice", "description": "Affects all customers",
        "category_hint": category or None, "priority_hint": priority or None,
    }
    requests[0].fulfill(status=422, json={"error": {"details": [
        {"loc": ["body", "description"], "msg": "Invalid description"}
    ]}})
    expect(page.get_by_text("Invalid description")).to_be_visible()
    expect(page.get_by_label("Description")).to_have_value("Affects all customers")
    with page.expect_request("**/tickets"):
        page.get_by_text("Submit Ticket").click()
    expect(page.get_by_role("status")).to_contain_text("duplicate")
    expect(page.get_by_label("Title")).to_be_disabled()
    page.get_by_text("Return to Form").click()
    expect(page.get_by_label("Title")).to_be_enabled()
    expect(page.get_by_label("Suggested Category")).to_have_value(category)
    assert len(requests) == 2


def test_resume_pending_and_retry_failed_classification(page):
    ticket = dict(id=42, title="Charged twice", description="Affects all customers",
                  category_hint=None, priority_hint="low", status="pending")
    page.clock.install()
    page.route("**/tickets", lambda route: route.fulfill(status=201, json=ticket))
    page.route("**/tickets/42", lambda route: route.fulfill(json=ticket))
    submit(page, priority="low")
    expect(page.get_by_role("status")).to_contain_text("#42")
    page.reload()
    expect(page.get_by_label("Suggested Priority")).to_have_value("low")
    expect(page.get_by_label("Title")).to_be_disabled()
    page.clock.fast_forward(30001)
    expect(page.get_by_role("status")).to_contain_text("may still be pending")
    with page.expect_response("**/tickets/42"):
        page.get_by_text("Check Status Again").click()
    expect(page.get_by_role("status")).to_contain_text("pending")
    ticket["status"] = "classification_failed"
    expect(page.get_by_role("status")).to_contain_text("Classification failed")
    retry = page.get_by_text("Retry Classification")
    page.route("**/tickets/42/classify", lambda route: route.fulfill(
        status=500, json={"error": {"code": "CLASSIFICATION_FAILED"}}
    ), times=1)
    with page.expect_response("**/tickets/42/classify") as failed:
        retry.click()
    assert failed.value.request.method == "POST"
    ticket.update(status="classified", category="billing", priority="urgent")
    page.route("**/tickets/42/classify", lambda route: route.fulfill(json=ticket))
    retry.click()
    expect(page.get_by_role("cell", name="urgent")).to_be_visible()


def test_confirmed_ticket_remains_visible_if_storage_is_full(page):
    page.add_init_script("""
        Storage.prototype.setItem = () => {
            throw new DOMException("Storage full", "QuotaExceededError");
        };
    """)
    page.reload()
    submit(page)
    expect(page.get_by_role("status")).to_contain_text("Ticket #")
    expect(page.get_by_role("cell", name="urgent")).to_be_visible()
