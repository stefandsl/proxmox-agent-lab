#!/usr/bin/env python3
"""Browser run against a real lab: log in, change the first password, create a desktop from the
frontend, open it and check that the screen stream paints. Saves screenshots without any secret.

Environment: PAL_URL, PAL_FIRST_LOGIN_FILE. Needs: pip install playwright, playwright install chromium.
The agent key dialog is closed before any screenshot is taken. On a failure the page, the console errors and the
last console API answers (status and path only) are saved or printed, so the cause is visible.
"""

import os
import sys
import time

from playwright.sync_api import sync_playwright

URL = os.environ["PAL_URL"]
with open(os.environ["PAL_FIRST_LOGIN_FILE"], encoding="utf-8") as fh:
    FIRST = fh.read().strip()
NEW = "ui-test-" + os.urandom(8).hex()
DESK = "ui-" + os.urandom(3).hex()
OUT = os.environ.get("PAL_UI_OUT", "/tmp")


def run(page, errors):
    page.goto(URL + "/")
    page.wait_for_url("**/lab/login")
    page.screenshot(path=os.path.join(OUT, "ui-1-login.png"))
    page.fill("#username", "operator")
    page.fill("#password", FIRST)
    page.click("#login-submit")
    page.wait_for_selector("#dlg-password[open]")
    page.fill("#password-current", FIRST)
    page.fill("#password-new", NEW)
    page.fill("#password-repeat", NEW)
    page.click("#password-form button[type=submit]")
    page.wait_for_selector("[data-desktop='desk-1']", timeout=30000)
    page.screenshot(path=os.path.join(OUT, "ui-2-dashboard.png"), full_page=True)

    page.click("#open-create")
    page.fill("#create-id", DESK)
    page.fill("#create-label", "creato dal test del frontend")
    page.click("#create-submit")
    page.wait_for_selector("#create-steps li.active")
    page.screenshot(path=os.path.join(OUT, "ui-3-progress.png"))
    page.wait_for_selector("#dlg-key[open]", timeout=600000)
    assert page.inner_text("#key-value").strip(), "the agent key is shown once"
    page.click("#key-close")
    card = page.wait_for_selector("[data-desktop='%s'][data-state='running']" % DESK, timeout=60000)
    assert "Non è una VM Proxmox" in card.inner_text()
    page.screenshot(path=os.path.join(OUT, "ui-4-two-desktops.png"), full_page=True)

    with page.context.expect_page() as popup:
        page.click("[data-desktop='%s'] a.button.strong" % DESK)
    view = popup.value
    view.wait_for_load_state()
    frame = view.frame_locator("#view-frame")
    frame.locator("canvas").first.wait_for(timeout=60000)
    time.sleep(6)
    painted = view.frames[1].evaluate(
        """() => { const c = document.querySelector('canvas'); const x = c.getContext('2d');
             const d = x.getImageData(0, 0, c.width, c.height).data; let lit = 0;
             for (let i = 0; i < d.length; i += 4 * 97) { if (d[i] + d[i + 1] + d[i + 2] > 60) lit++; }
             return { w: c.width, h: c.height, lit: lit }; }""")
    assert painted["w"] >= 800 and painted["lit"] > 200, "the screen stream did not paint: %r" % painted
    view.screenshot(path=os.path.join(OUT, "ui-5-desktop-open.png"))
    # The viewer fits a 1024 px window: no sideways scroll (the first real node showed 24 px of overflow).
    view.set_viewport_size({"width": 1024, "height": 768})
    time.sleep(1)
    widths = view.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")
    assert widths[0] <= widths[1], "the viewer scrolls sideways at 1024 px: %r" % widths
    view.close()

    # Workspace: the desktop is in the list, its screen opens in the page, and no width scrolls sideways.
    # Same tab: the browser was started with one page and no context of its own.
    page.goto(URL + "/lab/workspace#desktop/" + DESK)
    page.wait_for_selector(".ws-item.current >> text=%s" % DESK, timeout=30000)
    page.frame_locator(".ws-screen iframe").locator("canvas").first.wait_for(timeout=60000)
    assert page.inner_text("#ws-model") == "non configurato", "no model key is set on a new installation"
    assert page.is_hidden("#ws-form"), "a container desktop has no agent chat"
    assert page.is_hidden("#ws-resize"), "a container desktop has no size to change"
    assert page.evaluate("typeof window.palResize.open") == "function", "the resize dialog script is loaded"
    page.screenshot(path=os.path.join(OUT, "ui-6-workspace.png"))
    for width in (1440, 1024, 375):
        page.set_viewport_size({"width": width, "height": 800})
        time.sleep(1)
        widths = page.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")
        assert widths[0] <= widths[1], "the workspace scrolls sideways at %d px: %r" % (width, widths)
    page.set_viewport_size({"width": 1280, "height": 860})
    page.goto(URL + "/lab/")
    page.wait_for_selector("[data-desktop='%s'] button.danger >> text=Elimina" % DESK, timeout=30000)

    page.click("[data-desktop='%s'] button.danger >> text=Elimina" % DESK)
    page.fill("#confirm-input", DESK)
    page.click("#confirm-submit")
    page.wait_for_selector("[data-desktop='%s']" % DESK, state="detached", timeout=120000)
    assert not errors, "browser console errors: %r" % errors[:3]
    return painted


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 860})
        errors, answers = [], []
        # The upstream viewer inside the workspace frame runs noVNC, which writes this one line on every page opened
        # over plain HTTP at an address that is not localhost (this runner). The screen still paints (checked above
        # and by the canvas wait). An operator's browser reaches the lab on localhost through the tunnel, or on TLS.
        known = "noVNC requires a secure context (TLS)"
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" and known not in m.text else None)
        page.on("response", lambda r: answers.append("%s %s" % (r.status, r.url.split("?")[0].replace(URL, "")))
                if "/lab/api/" in r.url else None)
        try:
            painted = run(page, errors)
        except Exception:
            page.screenshot(path=os.path.join(OUT, "ui-fail.png"), full_page=True)
            print("PAL_UI console errors: %r" % errors[-5:])
            print("PAL_UI last API answers: %r" % answers[-12:])
            for sel in ("#create-steps", "#create-error", "#create-job-error"):
                try:
                    print("PAL_UI %s: %r" % (sel, page.inner_text(sel, timeout=2000)))
                except Exception as err:  # noqa: BLE001
                    print("PAL_UI %s: unreadable (%s)" % (sel, type(err).__name__))
            raise
        finally:
            browser.close()
    print("PAL_UI PASS desktop %s created from the frontend, opened, painted %r, removed" % (DESK, painted))


if __name__ == "__main__":
    try:
        main()
    except Exception as err:  # noqa: BLE001
        print("PAL_UI FAIL %r" % err)
        sys.exit(1)
