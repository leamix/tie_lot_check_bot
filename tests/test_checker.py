import sys
from pathlib import Path

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import tie_bot.checker as checker


def test_extract_lote_list_from_html():
    html = """
    <html>
      <body>
        <script>
          var lote_list = {"Barcelona":{"officinas":[{"name":"Office A","link":"office-a","officine_id":1}]}} ,
              loteOuter = document.querySelector('.lote-outer');
        </script>
      </body>
    </html>
    """

    parsed = checker._extract_lote_list_from_html(html)
    assert list(parsed.keys()) == ["Barcelona"]
    assert parsed["Barcelona"]["officinas"][0]["name"] == "Office A"


def test_office_options_from_lote_list_uses_province_mapping():
    lote_list = {
        "Barcelona": {
            "officinas": [
                {"name": "Office A", "link": "office-a", "officine_id": 1},
                {"name": "Office B", "link": "office-b", "officine_id": 2},
            ]
        }
    }

    options = checker._office_options_from_lote_list(lote_list, "barcelona")
    assert options == [
        checker.TieOption(value="office-a", label="Office A"),
        checker.TieOption(value="office-b", label="Office B"),
    ]


def test_find_office_entry_matches_by_label():
    lote_list = {
        "Barcelona": {
            "officinas": [
                {"name": "CNP Rambla", "link": "office-rambla", "officine_id": 56},
            ]
        }
    }

    office = checker._find_office_entry(lote_list, "Barcelona", "cnp rambla")
    assert office["officine_id"] == 56


def test_result_from_http_payload_uses_flag_message():
    params = checker.TieSearchParams(
        province="Barcelona",
        office="office-rambla",
        year=2026,
        lot_number=212,
    )
    payload = {
        "last_lote": "249",
        "client_lote": "212",
        "main_message": "Tie ready for collection",
        "intrpolat_message": "TIE ready, you can collect it",
        "flag_message": 3,
    }

    result = checker._result_from_http_payload(payload, params)
    assert result.is_ready is True
    assert result.current_lot == 249
    assert result.your_lot == 212


def test_result_from_http_payload_falls_back_to_configured_lot():
    params = checker.TieSearchParams(
        province="Barcelona",
        office="office-rambla",
        year=2026,
        lot_number=212,
    )
    payload = {
        "last_lote": "210",
        "client_lote": "",
        "main_message": "Tie not ready yet",
        "intrpolat_message": "Still not ready",
        "flag_message": 1,
    }

    result = checker._result_from_http_payload(payload, params)
    assert result.is_ready is False
    assert result.your_lot == 212


def test_infer_readiness_prefers_explicit_not_ready_status():
    assert checker._infer_readiness(
        raw_header="LOTE EXTRANJERÍA",
        status_text="TIE NOT READY YET",
        your_lot=0,
        current_lot=212,
        configured_lot=212,
    ) is False


def test_infer_readiness_requires_lot_to_move_past_target_without_status_text():
    assert checker._infer_readiness(
        raw_header="",
        status_text="",
        your_lot=0,
        current_lot=212,
        configured_lot=212,
    ) is False


def test_build_result_from_remote_status_ignores_ready_text_for_higher_target_lot():
    remote_status = checker.LotRemoteStatus(
        current_lot=249,
        status_text="Tie is ready for collection",
        raw_header="Tie ready for collection",
    )

    result = checker.build_result_from_remote_status(remote_status, lot_number=250)
    assert result.is_ready is False


def test_build_result_from_remote_status_uses_lot_progress_only():
    remote_status = checker.LotRemoteStatus(
        current_lot=251,
        status_text="Tie not ready yet",
        raw_header="Tie not ready yet",
        current_year=2026,
    )

    result = checker.build_result_from_remote_status(
        remote_status,
        lot_number=250,
        lot_year=2026,
    )
    assert result.is_ready is True


def test_build_result_from_remote_status_rejects_mismatched_years():
    remote_status = checker.LotRemoteStatus(
        current_lot=251,
        status_text="Tie not ready yet",
        raw_header="Tie not ready yet",
        current_year=2025,
    )

    result = checker.build_result_from_remote_status(
        remote_status,
        lot_number=250,
        lot_year=2026,
    )
    assert result.is_ready is False


@pytest.mark.asyncio
async def test_extract_select_options_skips_empty_placeholders():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 720})
        await page.set_content(
            """
            <html>
              <body>
                <select name="provinces">
                  <option value="">Select province</option>
                  <option value="BARCELONA">Barcelona</option>
                  <option value="MADRID">Madrid</option>
                </select>
              </body>
            </html>
            """
        )

        options = await checker.extract_select_options(page.locator('select[name="provinces"]'))

        assert options == [
            checker.TieOption(value="BARCELONA", label="Barcelona"),
            checker.TieOption(value="MADRID", label="Madrid"),
        ]
        await browser.close()


@pytest.mark.asyncio
async def test_fetch_office_options_dispatches_province_change():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 720})
        await page.set_content(
            """
            <html>
              <body>
                <select name="provinces" onchange="
                  const offices = document.querySelector('select[name=officine]');
                  offices.innerHTML = '<option value=>Select office</option>' +
                    '<option value=RAMBLA>CNP Rambla</option>' +
                    '<option value=BADALONA>CNP Badalona</option>';
                ">
                  <option value="">Select province</option>
                  <option value="BARCELONA">Barcelona</option>
                </select>
                <select name="officine">
                  <option value="">Select office</option>
                </select>
              </body>
            </html>
            """
        )

        options = await checker.fetch_office_options_from_page(page, "Barcelona")

        assert options == [
            checker.TieOption(value="RAMBLA", label="CNP Rambla"),
            checker.TieOption(value="BADALONA", label="CNP Badalona"),
        ]
        await browser.close()


@pytest.mark.asyncio
async def test_dismiss_cookie_banner_handles_ez_cmp_overlay():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 720})
        await page.set_content(
            """
            <html>
              <head>
                <style>
                  body { margin: 0; font-family: sans-serif; }
                  main { padding: 48px; }
                  #target {
                    margin-top: 120px;
                    width: 240px;
                    height: 56px;
                  }
                  #ez-cookie-dialog-wrapper {
                    position: fixed;
                    inset: 0;
                    z-index: 9999;
                    background: rgba(0, 0, 0, 0.45);
                    display: flex;
                    align-items: center;
                    justify-content: center;
                  }
                  #ez-cookie-dialog {
                    background: white;
                    padding: 24px;
                    border-radius: 12px;
                  }
                </style>
              </head>
              <body>
                <main>
                  <button id="target" type="button" onclick="window.tieClicked = true">
                    Check my TIE
                  </button>
                </main>
                <div id="ez-cmpv2-container">
                  <div id="ez-cookie-dialog-wrapper">
                    <div id="ez-cookie-dialog" role="dialog" aria-modal="true">
                      <span id="button-row">
                        <button
                          id="ez-accept-all"
                          type="button"
                          onclick="document.getElementById('ez-cmpv2-container').remove()"
                        >
                          Continue with Recommended Cookies
                        </button>
                      </span>
                    </div>
                  </div>
                </div>
                <script>
                  window.tieClicked = false;
                </script>
              </body>
            </html>
            """
        )

        await checker._dismiss_cookie_banner(page)
        await page.get_by_role("button", name="Check my TIE").click(timeout=1_000)

        assert await page.evaluate("window.tieClicked") is True
        await browser.close()


@pytest.mark.asyncio
async def test_wait_for_result_ignores_background_network_noise():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 720})

        async def fulfill_pulse(route):
            await route.fulfill(status=204, body="")

        await page.route("**/pulse*", fulfill_pulse)
        await page.set_content(
            """
            <html>
              <body>
                <button
                  id="submit"
                  type="button"
                  onclick="
                    document.getElementById('result').textContent = 'Check result';
                    window.tiePulse = setInterval(() => {
                      fetch('https://pulse.invalid/pulse?' + Date.now(), { mode: 'no-cors' }).catch(() => {});
                    }, 100);
                  "
                >
                  Check my TIE
                </button>
                <div id="result"></div>
              </body>
            </html>
            """
        )

        await page.get_by_role("button", name="Check my TIE").click(timeout=1_000)

        with pytest.raises(PlaywrightTimeoutError):
            await page.wait_for_load_state("networkidle", timeout=1_000)

        await checker._wait_for_result(page, timeout=2_000)
        assert await page.locator("#result").inner_text() == "Check result"

        await page.evaluate("clearInterval(window.tiePulse)")
        await browser.close()


@pytest.mark.asyncio
async def test_extract_lots_prefers_result_block_over_instructional_copy():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 720})
        await page.set_content(
            """
            <html>
              <body>
                <section>
                  <h1>Check if your TIE card is ready</h1>
                  <p>
                    Enter your lot number and find out if your TIE card is ready for collection at the
                    police station. Check its status and the current lot using the latest available data
                    for your office.
                  </p>
                  <div>CNP COMISARIA BADALONA, AVDA. DELS VENTS, 9</div>
                </section>

                <section>
                  <h2>Check result</h2>
                  <div>
                    <h3>Tie not ready yet</h3>
                    <p>Your card is not ready yet.</p>
                  </div>
                  <div>
                    <div>Your lot number</div>
                    <div>212</div>
                  </div>
                  <div>
                    <div>Current lot</div>
                    <div>201</div>
                  </div>
                </section>
              </body>
            </html>
            """
        )

        assert await checker._extract_lots(page) == (212, 201)
        await browser.close()


@pytest.mark.asyncio
async def test_extract_header_prefers_result_status_heading():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 720})
        await page.set_content(
            """
            <html>
              <body>
                <section>
                  <h1>LOTE EXTRANJERÍA</h1>
                  <p>Check the current lot for your office.</p>
                </section>

                <section>
                  <h2>Check result</h2>
                  <div>
                    <h3>Tie not ready yet</h3>
                    <p>Your card is not ready yet.</p>
                  </div>
                  <div>
                    <div>Your lot number</div>
                    <div>212</div>
                  </div>
                  <div>
                    <div>Current lot</div>
                    <div>201</div>
                  </div>
                </section>
              </body>
            </html>
            """
        )

        assert await checker._extract_header(page) == "Tie not ready yet"
        await browser.close()
