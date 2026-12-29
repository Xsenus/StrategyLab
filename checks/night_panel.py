"""Opt-in browser checks. Requires a prepared, idle test instance and Chrome."""

import os
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

if __package__:
    from .night_audit import daily_id
else:
    from night_audit import daily_id

URL = "http://127.0.0.1:5189"


def idle_state(p):
    reply = p.request.get(URL + "/api/state")
    if reply.status != 200:
        raise RuntimeError("Cannot verify the test panel")
    state = reply.json()
    if (state.get("test") is not True or state.get("queueStopped") is not False
            or any(j["state"] in ("queued", "running") for j in state["jobs"])):
        raise RuntimeError("An idle test panel with an open queue is required")
    return state


def completed_job(p, day, job_id):
    # The current night in /api/state may have advanced after both submissions.
    rows = [j for j in idle_state(p)["jobs"] if j["id"] == job_id]
    if len(rows) != 1:
        raise RuntimeError("Expected one job for the submitted night")
    row = rows[0]
    if (row["state"] != "completed" or row["spec"]["mode"] != "research"
            or row["spec"]["day"] != day or not row["digest"] or row["variants"] != 6):
        raise RuntimeError("Expected a completed research job for the submitted day")
    return row


def check(p):
    issues = []
    p.on("pageerror", lambda e: issues.append(str(e)))
    p.set_default_timeout(15000)
    night = idle_state(p)["night"]
    day = night["day"]
    job_id = daily_id(day)
    if night["id"] != job_id:
        raise RuntimeError("Inconsistent night identifier")
    el = p.locator
    p.goto(URL)
    p.wait_for_selector("#health.ok")

    def screen(name):
        folder = os.getenv("SL_REVIEW")
        if folder:
            p.screenshot(path=Path(folder) / (name + ".png"))

    def open_night():
        current = idle_state(p)["night"]
        if current["day"] != day or current["id"] != job_id:
            raise RuntimeError("The Novosibirsk day changed before submission")
        el("#start").press("Enter")
        el("input[value=research]").check()
        with p.expect_response(lambda r: r.url == URL + "/api/research" and r.request.method == "POST") as pending:
            el("#submit").press("Enter")
        reply = pending.value
        if reply.status != 200 or reply.json()["id"] != job_id:
            raise RuntimeError("Research submission did not confirm the expected job")
        expect(el("#notice")).to_contain_text("Проверено вариантов — 6", timeout=20000)
        p.wait_for_selector("#study:not([hidden])")
        expect(el("#count")).to_have_text("6")
        p.wait_for_selector("#plot svg")
        return completed_job(p, day, job_id)

    first = open_night()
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
    if open_night() != first:
        raise RuntimeError("Replay changed the completed job")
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
