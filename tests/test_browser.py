"""The web app in a real browser, served by scripts/local.py."""

import importlib.util
import pathlib
import threading

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def url():
    spec = importlib.util.spec_from_file_location("local", ROOT / "scripts" / "local.py")
    local = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(local)
    with local.local_server() as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://localhost:{server.server_port}/"
        server.shutdown()


@pytest.fixture
def page(url):
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.accept_dialogs = lambda dialog: dialog.accept()  # "Delete this item?" -> yes
        page.on("dialog", page.accept_dialogs)
        page.goto(url)
        yield page
        browser.close()
        assert errors == []


def sign_in(page, user):
    page.get_by_role("button", name="Sign in", exact=True).click()
    page.get_by_role("button", name=f"Sign in as {user}").click()
    expect(page.get_by_text("Signed in")).to_be_visible()


def add(page, title, description=""):
    page.get_by_label("Title").fill(title)
    page.get_by_label("Description").fill(description)
    page.get_by_role("button", name="Add item").click()
    expect(card(page, title)).to_be_visible()


def card(page, title):
    return page.locator("article").filter(has=page.get_by_role("heading", name=title, exact=True))


def test_a_user_can_create_edit_and_delete_an_item(page):
    sign_in(page, "alice")
    add(page, "Buy milk", "Two litres")

    card(page, "Buy milk").get_by_role("button", name="Edit").click()
    page.get_by_label("Title").fill("Buy oat milk")
    page.get_by_role("button", name="Save changes").click()
    expect(card(page, "Buy oat milk")).to_contain_text("Two litres")

    card(page, "Buy oat milk").get_by_role("button", name="Delete").click()
    expect(page.get_by_text("No items yet.")).to_be_visible()


def test_each_user_sees_only_their_own_items(page):
    sign_in(page, "alice")
    add(page, "Alice's note")
    page.get_by_role("button", name="Sign out").click()

    sign_in(page, "bob")

    expect(page.get_by_text("No items yet.")).to_be_visible()
    expect(page.get_by_text("Alice's note")).to_have_count(0)


def test_deleting_the_item_being_edited_returns_the_form_to_adding(page):
    sign_in(page, "alice")
    add(page, "Old note")
    card(page, "Old note").get_by_role("button", name="Edit").click()

    card(page, "Old note").get_by_role("button", name="Delete").click()
    expect(page.get_by_text("No items yet.")).to_be_visible()

    expect(page.get_by_label("Title")).to_have_value("")
    add(page, "New note")


def test_an_edit_can_be_cancelled(page):
    sign_in(page, "alice")
    add(page, "Keep me")
    card(page, "Keep me").get_by_role("button", name="Edit").click()
    page.get_by_label("Title").fill("Changed my mind")

    page.get_by_role("button", name="Cancel").click()

    add(page, "Second note")
    expect(card(page, "Keep me")).to_be_visible()
    expect(page.get_by_role("button", name="Cancel")).to_be_hidden()


def test_refreshing_again_before_the_list_arrives_does_not_duplicate_items(page):
    sign_in(page, "alice")
    add(page, "Only once")

    # Click in one turn of the event loop, so that no request has finished yet.
    page.evaluate("() => { for (let i = 0; i < 3; i++) document.getElementById('refresh-button').click(); }")
    page.wait_for_load_state("networkidle")

    expect(card(page, "Only once")).to_have_count(1)


def test_an_item_is_kept_when_the_delete_question_is_declined(page):
    sign_in(page, "alice")
    add(page, "Precious")
    page.remove_listener("dialog", page.accept_dialogs)
    page.once("dialog", lambda dialog: dialog.dismiss())

    card(page, "Precious").get_by_role("button", name="Delete").click()

    expect(card(page, "Precious")).to_be_visible()


def test_a_refused_sign_in_says_so_instead_of_showing_nothing(page, url):
    page.goto(url + "?error=access_denied&error_description=Nope")

    expect(page.get_by_text("Sign-in was not completed.")).to_be_visible()
    expect(page.get_by_text("Nope")).to_have_count(0)  # Text from the address bar is not shown.
    assert page.url == url
