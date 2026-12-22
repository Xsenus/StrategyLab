"""Opt-in browser checks. Requires a prepared, idle test instance and Chrome."""

import os
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

URL = "http://127.0.0.1:5189"


def check(p):
    issues = []
    p.on("pageerror", lambda e: issues.append(str(e)))
    p.set_default_timeout(15000)
    state = p.request.get(URL + "/api/state").json()
    if not state["test"] or any(
        j["state"] in ("queued", "running") for j in state["jobs"]
    ):
        raise RuntimeError("An idle test panel is required")
    el = p.locator
    p.goto(URL)
    p.wait_for_selector("#health.ok")

    def screen(name):
        folder = os.getenv("SL_REVIEW")
        if folder:
            p.screenshot(path=Path(folder) / (name + ".png"))

    def open_night():
        el("#start").press("Enter")
        el("input[value=research]").check()
        el("#submit").press("Enter")
        expect(el("#notice")).to_contain_text("Проверено вариантов — 6", timeout=20000)
        p.wait_for_selector("#study:not([hidden])")
        expect(el("#count")).to_have_text("6")
        p.wait_for_selector("#plot svg")

    open_night()
    el("#morning").press("Enter")
    expect(el("#content")).to_contain_text("ИИ-исследователь")
    screen("night-summary")
    p.keyboard.press("Escape")
    expect(el("#morning")).to_be_focused()
    el("#scope").select_option("researcher")
    expect(el("#count")).to_have_text("3")
    el("#rows .cell").first.press("Enter")
    expect(el("#details")).to_be_enabled()
    el("#details").press("Enter")
    expect(el("#content")).to_contain_text("ИИ-критик")
    expect(el("#content")).to_contain_text("ИИ-исследователь")
    screen("night-detail")
    p.keyboard.press("Escape")
    expect(el("#details")).to_be_focused()
    el("#scope").select_option("baseline")
    expect(el("#count")).to_have_text("3")
    for width in (1440, 1080, 981, 980, 979, 850, 768, 641, 640, 639, 390, 320):
        p.set_viewport_size({"width": width, "height": 1000})
        assert p.evaluate("document.documentElement.scrollWidth<=innerWidth"), width
        if width in (1440, 390, 320):
            screen(f"night-{width}")
    el("#start").click()
    el("input[value=explore]").check()
    el("select[name=family]").select_option("combined")
    el("input[name=step]").fill("1")
    expect(el("#submit")).to_be_disabled()
    expect(el("#formError")).to_contain_text("160")
    assert p.evaluate(
        "document.querySelector('#new').scrollWidth<=document.querySelector('#new').clientWidth"
    )
    el("input[name=step]").fill("50")
    expect(el("#budget")).to_contain_text("126")
    el("select[name=family]").select_option("rsi-and-macd")
    el("select[name=symbol]").select_option("ETH")
    expect(el("#budget")).to_contain_text("3")
    screen("night-picker")
    el("#submit").click()
    expect(el("#notice")).to_contain_text("Проверено вариантов — 3", timeout=24000)
    expect(el("#count")).to_have_text("3")
    expect(el("#legend")).to_contain_text("RSI + MACD")
    expect(el("#details")).to_be_enabled()
    el("#details").press("Enter")
    expect(el("#content")).to_contain_text("оба условия")
    p.keyboard.press("Escape")
    open_night()
    jobs = p.request.get(URL + "/api/state").json()
    assert sum(j["id"] == jobs["night"]["id"] for j in jobs["jobs"]) == 1
    assert not issues, issues
    print(
        "Nightly report, equal arms, diagnostics, keyboard, small screens, budget, combo and same-day replay passed."
    )


if __name__ == "__main__":
    with sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome", headless=True)
        check(
            chrome.new_page(
                locale="ru-RU",
                reduced_motion="reduce",
                viewport={"width": 1440, "height": 1020},
            )
        )
        chrome.close()
