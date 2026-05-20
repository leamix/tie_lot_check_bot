import asyncio
import http.cookiejar
import json
import logging
import random
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.async_api import Browser
else:
    Browser = Any

try:
    from playwright.async_api import async_playwright
except Exception:  # pragma: no cover - optional runtime dependency
    async_playwright = None

logger = logging.getLogger(__name__)

SNAPSHOTS_DIR = Path("memory/snapshots")
STATUS_URL = "https://form24.es/en/lote/tie-status"
CHECK_URL = "https://form24.es/en/lote/check/is-ready"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
CSRF_TOKEN_PATTERN = re.compile(r'name="_token" value="([^"]+)"')
NEGATIVE_READY_MARKERS = (
    "not ready",
    "not ready yet",
    "still not ready",
)
POSITIVE_READY_MARKERS = (
    "is ready",
    "ready for collection",
    "ready to collect",
    "ready for pickup",
)
LOT_WITH_YEAR_PATTERN = re.compile(r"^(?P<lot>\d+)\s*[/.-]\s*(?P<year>20\d{2})$")
YEAR_WITH_LOT_PATTERN = re.compile(r"^(?P<year>20\d{2})\s*[/.-]\s*(?P<lot>\d+)$")


def _norm_key(s: str) -> str:
    return " ".join(s.strip().casefold().split())


async def _select_option_fuzzy(select, wanted: str, field: str) -> None:
    """Pick <select> option; form24 uses Title Case keys (e.g. Barcelona) while .env may be BARCELONA."""
    wanted_clean = wanted.strip()
    if not wanted_clean:
        raise ValueError(f"{field} is empty")

    opts = select.locator("option")
    count = await opts.count()
    pairs: list[tuple[str, str]] = []
    for i in range(count):
        opt = opts.nth(i)
        text = (await opt.inner_text()).strip()
        val = (await opt.get_attribute("value")) or ""
        if not text and not val:
            continue
        pairs.append((text, val))

    wn = _norm_key(wanted_clean)

    for text, val in pairs:
        if _norm_key(text) == wn or (val and _norm_key(val) == wn):
            pick = val if val else text
            await select.select_option(value=pick)
            return

    for text, val in pairs:
        t = _norm_key(text)
        if wn and (wn in t or t in wn):
            pick = val if val else text
            await select.select_option(value=pick)
            return

    preview = ", ".join(repr(t) for t, _ in pairs[:15])
    raise ValueError(f"No {field} matching {wanted_clean!r}. Sample options: {preview}")


async def _dismiss_cookie_banner(page) -> None:
    # Cookie offcanvas is shown ~2s after load (site script); poll briefly.
    overlay = page.locator("#ez-cmpv2-container, #ez-cookie-dialog-wrapper")
    buttons = [
        page.locator("#accept-cookie"),
        page.locator("#ez-accept-all"),
        page.locator("#ez-reject-all"),
        page.locator("button:has-text('Allow Cookies')"),
        page.locator("button:has-text('Continue with Recommended Cookies')"),
        page.locator("button:has-text('Declines')"),
    ]
    for _ in range(12):
        for btn in buttons:
            try:
                if await btn.is_visible():
                    await btn.click(timeout=3_000)
                    try:
                        await overlay.first.wait_for(state="hidden", timeout=3_000)
                    except Exception:
                        await page.wait_for_timeout(400)
                    return
            except Exception:
                pass
        await page.wait_for_timeout(500)


async def _wait_for_result(page, timeout: int = 15_000) -> None:
    # form24 keeps background ad/analytics traffic alive, so networkidle is unreliable here.
    await page.wait_for_selector("text=Check result", timeout=timeout)


@dataclass
class TieOption:
    value: str
    label: str


@dataclass
class TieSearchParams:
    province: str
    office: str
    year: int
    lot_number: int


@dataclass
class CheckResult:
    is_ready: bool
    your_lot: int
    current_lot: int
    status_text: str
    raw_header: str
    snapshot_path: str | None = None
    error: str | None = None

    @classmethod
    def error_result(cls, message: str) -> "CheckResult":
        return cls(
            is_ready=False,
            your_lot=0,
            current_lot=0,
            status_text="",
            raw_header="",
            error=message,
        )


@dataclass
class LotRemoteStatus:
    current_lot: int
    status_text: str
    raw_header: str
    current_year: int | None = None


async def extract_select_options(select) -> list[TieOption]:
    opts = select.locator("option")
    count = await opts.count()
    options: list[TieOption] = []
    for i in range(count):
        opt = opts.nth(i)
        text = (await opt.inner_text()).strip()
        value = ((await opt.get_attribute("value")) or "").strip()
        if not value:
            continue
        label = text or value
        if _norm_key(label).startswith("select "):
            continue
        options.append(TieOption(value=value, label=label))
    return options


LOTE_LIST_PATTERN = re.compile(
    r"var\s+lote_list\s*=\s*(\{.*?\})\s*,\s*loteOuter",
    flags=re.DOTALL,
)


def _extract_lote_list_from_html(html: str) -> dict[str, dict]:
    match = LOTE_LIST_PATTERN.search(html)
    if not match:
        raise ValueError("Could not find lote_list in tie-status page")
    raw_json = match.group(1)
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("Invalid lote_list payload type")
    return data


def _fetch_lote_list_http_sync(timeout: int = 30) -> dict[str, dict]:
    request = urllib.request.Request(
        STATUS_URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        html = response.read().decode("utf-8", errors="replace")
    return _extract_lote_list_from_html(html)


async def _fetch_lote_list_http(timeout: int = 30) -> dict[str, dict]:
    return await asyncio.to_thread(_fetch_lote_list_http_sync, timeout)


async def fetch_all_lote_options(timeout: int = 30) -> tuple[list[TieOption], dict[str, list[TieOption]]]:
    lote_list = await _fetch_lote_list_http(timeout=timeout)
    province_options = _province_options_from_lote_list(lote_list)
    office_map: dict[str, list[TieOption]] = {}
    for province in province_options:
        office_map[province.value] = _office_options_from_lote_list(lote_list, province.value)
    return province_options, office_map


def _find_province_key(lote_list: dict[str, dict], province: str) -> str:
    wanted_clean = province.strip()
    if not wanted_clean:
        raise ValueError("province is empty")

    wanted_norm = _norm_key(wanted_clean)
    keys = list(lote_list.keys())

    for key in keys:
        if _norm_key(key) == wanted_norm:
            return key

    for key in keys:
        key_norm = _norm_key(key)
        if wanted_norm and (wanted_norm in key_norm or key_norm in wanted_norm):
            return key

    preview = ", ".join(repr(key) for key in keys[:15])
    raise ValueError(f"No province matching {province!r}. Sample provinces: {preview}")


def _office_options_from_lote_list(lote_list: dict[str, dict], province: str) -> list[TieOption]:
    province_key = _find_province_key(lote_list, province)
    province_data = lote_list.get(province_key) or {}
    offices = province_data.get("officinas") or []
    options: list[TieOption] = []
    for office in offices:
        if not isinstance(office, dict):
            continue
        label = str(office.get("name") or "").strip()
        value = str(office.get("link") or "").strip()
        if not label or not value:
            continue
        options.append(TieOption(value=value, label=label))
    return options


def _province_options_from_lote_list(lote_list: dict[str, dict]) -> list[TieOption]:
    return [TieOption(value=province, label=province) for province in lote_list]


def _extract_csrf_token_from_html(html: str) -> str:
    match = CSRF_TOKEN_PATTERN.search(html)
    if not match:
        raise ValueError("Could not find CSRF token on tie-status page")
    token = match.group(1).strip()
    if not token:
        raise ValueError("CSRF token is empty")
    return token


def _find_office_entry(lote_list: dict[str, dict], province: str, office: str) -> dict:
    province_key = _find_province_key(lote_list, province)
    offices = (lote_list.get(province_key) or {}).get("officinas") or []
    wanted_norm = _norm_key(office)
    if not wanted_norm:
        raise ValueError("office is empty")

    def norm_value(entry: dict, key: str) -> str:
        return _norm_key(str(entry.get(key) or ""))

    for entry in offices:
        if not isinstance(entry, dict):
            continue
        if wanted_norm in {norm_value(entry, "name"), norm_value(entry, "link")}:
            return entry

    for entry in offices:
        if not isinstance(entry, dict):
            continue
        name_norm = norm_value(entry, "name")
        link_norm = norm_value(entry, "link")
        if (name_norm and wanted_norm in name_norm) or (link_norm and wanted_norm in link_norm):
            return entry

    preview = ", ".join(repr(str((entry or {}).get("name") or "")) for entry in offices[:10])
    raise ValueError(f"No office matching {office!r} in province {province_key!r}. Sample offices: {preview}")


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return default


def _parse_lot_with_optional_year(value) -> tuple[int, int | None]:
    text = str(value or "").strip()
    if not text:
        return 0, None

    direct_number = _safe_int(text, default=0)
    if direct_number > 0:
        return direct_number, None

    lot_with_year = LOT_WITH_YEAR_PATTERN.match(text)
    if lot_with_year:
        return int(lot_with_year.group("lot")), int(lot_with_year.group("year"))

    year_with_lot = YEAR_WITH_LOT_PATTERN.match(text)
    if year_with_lot:
        return int(year_with_lot.group("lot")), int(year_with_lot.group("year"))

    return 0, None


def _extract_payload_year(payload: dict, *keys: str) -> int | None:
    for key in keys:
        year = _safe_int(payload.get(key), default=0)
        if 2000 <= year <= 2100:
            return year
    return None


def _status_parts_from_payload(payload: dict) -> tuple[str, str]:
    raw_header = str(payload.get("main_message") or "").strip()
    status_parts = [
        str(payload.get("intrpolat_message") or "").strip(),
        str(payload.get("main_message_sub") or "").strip(),
        str(payload.get("num_left_message") or "").strip(),
    ]
    status_text = " ".join(part for part in status_parts if part).strip()
    return raw_header, status_text


def _remote_status_from_http_payload(payload: dict) -> LotRemoteStatus:
    raw_header, status_text = _status_parts_from_payload(payload)
    current_lot, lot_year = _parse_lot_with_optional_year(payload.get("last_lote"))
    payload_year = _extract_payload_year(payload, "last_lote_year", "year", "client_year")
    return LotRemoteStatus(
        current_lot=current_lot,
        status_text=status_text,
        raw_header=raw_header,
        current_year=lot_year or payload_year,
    )


def build_result_from_remote_status(
    remote_status: LotRemoteStatus,
    lot_number: int,
    lot_year: int | None = None,
) -> CheckResult:
    # Remote lot status is fetched with a synthetic lot value to deduplicate
    # requests across users. Therefore text markers in that payload may refer
    # to a different lot and must not drive readiness for a user's target lot.
    target_lot = int(lot_number)
    target_year = int(lot_year) if lot_year is not None else None
    current_year = remote_status.current_year if remote_status.current_year is not None else target_year
    years_match = target_year is None or current_year is None or current_year == target_year
    is_ready = (
        years_match
        and target_lot > 0
        and remote_status.current_lot > 0
        and remote_status.current_lot > target_lot
    )
    return CheckResult(
        is_ready=is_ready,
        your_lot=target_lot,
        current_lot=remote_status.current_lot,
        status_text=remote_status.status_text,
        raw_header=remote_status.raw_header,
    )


def _result_from_http_payload(payload: dict, params: TieSearchParams) -> CheckResult:
    raw_header, status_text = _status_parts_from_payload(payload)

    your_lot, your_lot_year = _parse_lot_with_optional_year(payload.get("client_lote"))
    if your_lot <= 0 and params.lot_number > 0:
        your_lot = params.lot_number
    current_lot, current_lot_year = _parse_lot_with_optional_year(payload.get("last_lote"))

    flag = _safe_int(payload.get("flag_message"), default=0)
    if flag == 3:
        is_ready = True
    elif flag == 1:
        is_ready = False
    else:
        is_ready = _infer_readiness(
            raw_header=raw_header,
            status_text=status_text,
            your_lot=your_lot,
            current_lot=current_lot,
            configured_lot=params.lot_number,
            configured_year=params.year,
            your_lot_year=your_lot_year,
            current_lot_year=current_lot_year
            or _extract_payload_year(payload, "last_lote_year", "year", "client_year"),
        )

    return CheckResult(
        is_ready=is_ready,
        your_lot=your_lot,
        current_lot=current_lot,
        status_text=status_text,
        raw_header=raw_header,
    )


def _fetch_check_payload_http_sync(
    province: str,
    office: str,
    year: int,
    client_lot: int,
    timeout: int = 45,
) -> dict:
    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))

    get_request = urllib.request.Request(
        STATUS_URL,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    with opener.open(get_request, timeout=timeout) as response:
        status_html = response.read().decode("utf-8", errors="replace")

    token = _extract_csrf_token_from_html(status_html)
    lote_list = _extract_lote_list_from_html(status_html)
    province_key = _find_province_key(lote_list, province)
    office_entry = _find_office_entry(lote_list, province_key, office)

    post_payload = urllib.parse.urlencode(
        {
            "provinces": province_key,
            "officine": str(office_entry.get("link") or ""),
            "year": str(year),
            "client_lote": str(client_lot),
            "officine_id": str(office_entry.get("officine_id") or ""),
            "usr_agent": DEFAULT_USER_AGENT,
            "_token": token,
        }
    ).encode("utf-8")

    post_request = urllib.request.Request(
        CHECK_URL,
        data=post_payload,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://form24.es",
            "Referer": STATUS_URL,
        },
        method="POST",
    )
    with opener.open(post_request, timeout=timeout) as response:
        response_text = response.read().decode("utf-8", errors="replace")

    payload = json.loads(response_text)
    if not isinstance(payload, dict):
        raise ValueError("Invalid check response payload type")
    if payload.get("message") and not payload.get("main_message") and not payload.get("last_lote"):
        raise ValueError(str(payload.get("message")))
    return payload


def _check_tie_status_http_sync(params: TieSearchParams, timeout: int = 45) -> CheckResult:
    payload = _fetch_check_payload_http_sync(
        province=params.province,
        office=params.office,
        year=params.year,
        client_lot=params.lot_number,
        timeout=timeout,
    )
    return _result_from_http_payload(payload, params)


def _fetch_remote_lot_status_http_sync(
    province: str,
    office: str,
    year: int,
    timeout: int = 45,
) -> LotRemoteStatus:
    payload = _fetch_check_payload_http_sync(
        province=province,
        office=office,
        year=year,
        client_lot=1,
        timeout=timeout,
    )
    return _remote_status_from_http_payload(payload)


async def fetch_remote_lot_status(
    province: str,
    office: str,
    year: int,
    timeout: int = 45,
) -> LotRemoteStatus:
    return await asyncio.to_thread(
        _fetch_remote_lot_status_http_sync,
        province,
        office,
        year,
        timeout,
    )


async def fetch_remote_lot_status_with_retry(
    province: str,
    office: str,
    year: int,
    timeout: int = 45,
    attempts: int = 3,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 12.0,
    jitter_seconds: float = 0.3,
) -> LotRemoteStatus:
    total_attempts = max(1, int(attempts))
    last_exc: Exception | None = None
    for attempt in range(1, total_attempts + 1):
        try:
            return await fetch_remote_lot_status(
                province=province,
                office=office,
                year=year,
                timeout=timeout,
            )
        except Exception as exc:
            last_exc = exc
            if attempt >= total_attempts:
                break
            delay = min(max_delay_seconds, base_delay_seconds * (2 ** (attempt - 1)))
            delay += random.uniform(0, max(0.0, jitter_seconds))
            logger.warning(
                "Remote lot fetch failed attempt %s/%s for province=%r office=%r year=%s: %s. Retrying in %.2fs",
                attempt,
                total_attempts,
                province,
                office,
                year,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


async def fetch_province_options_from_page(page) -> list[TieOption]:
    province_selector = page.locator('select[name="provinces"]')
    await province_selector.wait_for(state="visible", timeout=30_000)
    await page.wait_for_function(
        """() => {
            const s = document.querySelector('select[name="provinces"]');
            return !!(s && s.options && s.options.length > 0);
        }""",
        timeout=30_000,
    )
    return await extract_select_options(province_selector)


async def fetch_office_options_from_page(page, province: str) -> list[TieOption]:
    province_selector = page.locator('select[name="provinces"]')
    await province_selector.wait_for(state="visible", timeout=30_000)
    await _select_option_fuzzy(province_selector, province, "province")
    await province_selector.evaluate(
        "el => el.dispatchEvent(new Event('change', { bubbles: true }))"
    )
    await page.wait_for_function(
        """() => {
            const s = document.querySelector('select[name="officine"]');
            return !!(s && s.options && s.options.length > 1);
        }""",
        timeout=30_000,
    )
    return await extract_select_options(page.locator('select[name="officine"]'))


async def fetch_province_options(browser: Browser | None) -> list[TieOption]:
    try:
        lote_list = await _fetch_lote_list_http()
        return _province_options_from_lote_list(lote_list)
    except Exception as exc:
        if browser is None:
            raise
        logger.warning("Could not load province options via HTTP, falling back to browser: %s", exc)

    context = await browser.new_context()
    page = await context.new_page()
    try:
        await page.goto(STATUS_URL, wait_until="domcontentloaded", timeout=45_000)
        await _dismiss_cookie_banner(page)
        return await fetch_province_options_from_page(page)
    finally:
        await context.close()


async def fetch_office_options(browser: Browser | None, province: str) -> list[TieOption]:
    try:
        lote_list = await _fetch_lote_list_http()
        return _office_options_from_lote_list(lote_list, province)
    except Exception as exc:
        if browser is None:
            raise
        logger.warning(
            "Could not load office options via HTTP, falling back to browser (province=%r): %s",
            province,
            exc,
        )

    context = await browser.new_context()
    page = await context.new_page()
    try:
        await page.goto(STATUS_URL, wait_until="domcontentloaded", timeout=45_000)
        await _dismiss_cookie_banner(page)
        return await fetch_office_options_from_page(page, province)
    finally:
        await context.close()


async def check_tie_status(params: TieSearchParams, browser: Browser | None = None) -> CheckResult:
    try:
        remote_status = await fetch_remote_lot_status(
            province=params.province,
            office=params.office,
            year=params.year,
        )
        result = build_result_from_remote_status(
            remote_status,
            params.lot_number,
            lot_year=params.year,
        )
        logger.info(
            "Check complete: header=%r your=%s current=%s ready=%s",
            result.raw_header,
            result.your_lot,
            result.current_lot,
            result.is_ready,
        )
        return result
    except Exception as exc:
        logger.exception("Check failed: %s", exc)
        return CheckResult.error_result(str(exc))


async def _extract_header(page) -> str:
    result_heading, _ = await _extract_result_block(page)
    if result_heading:
        return result_heading
    try:
        el = await page.query_selector("h2, h1, [class*='title'], [class*='status-title']")
        if el:
            return (await el.inner_text()).strip()
    except Exception:
        pass
    # fallback: grab any prominent text containing TIE
    try:
        body = await page.inner_text("body")
        for line in body.splitlines():
            line = line.strip()
            if "TIE" in line and len(line) < 60:
                return line
    except Exception:
        pass
    return ""


async def _extract_result_block(page) -> tuple[str, str]:
    try:
        data = await page.evaluate(
            """() => {
                const normalize = (value) => (value || "").replace(/\\s+/g, " ").trim();
                const candidates = Array.from(document.querySelectorAll("section, article, div"))
                    .map((element) => {
                        const text = normalize(element.innerText || element.textContent);
                        return { element, text };
                    })
                    .filter(
                        ({ text }) =>
                            /check result/i.test(text) &&
                            /your lot number/i.test(text) &&
                            /current lot/i.test(text)
                    )
                    .sort((left, right) => left.text.length - right.text.length);
                if (!candidates.length) {
                    return { heading: "", text: "" };
                }

                const root = candidates[0].element;
                const heading = Array.from(root.querySelectorAll("h1, h2, h3, h4"))
                    .map((element) => normalize(element.textContent))
                    .find((text) => text && !/check result/i.test(text)) || "";

                return {
                    heading,
                    text: normalize(root.innerText || root.textContent),
                };
            }"""
        )
        if isinstance(data, dict):
            heading = str(data.get("heading") or "").strip()
            text = str(data.get("text") or "").strip()
            return heading, text
    except Exception:
        pass
    return "", ""


def _extract_lot_from_text(text: str, label_pattern: str) -> int:
    match = re.search(rf"{label_pattern}[^\d]{{0,40}}(\d+)", text, flags=re.IGNORECASE)
    if not match:
        return 0
    return int(match.group(1))


async def _extract_lots(page) -> tuple[int, int]:
    your_lot = 0
    current_lot = 0
    try:
        _, result_text = await _extract_result_block(page)
        if result_text:
            your_lot = _extract_lot_from_text(result_text, r"your lot(?: number)?")
            current_lot = _extract_lot_from_text(result_text, r"current lot")
        if your_lot <= 0 and current_lot <= 0:
            body = " ".join((await page.inner_text("body")).split())
            your_lot = _extract_lot_from_text(body, r"your lot(?: number)?")
            current_lot = _extract_lot_from_text(body, r"current lot")
        if your_lot > 0 or current_lot > 0:
            return your_lot, current_lot

        # Look for elements labelled "Your lot number" and "Current lot"
        elements = await page.query_selector_all("[class*='lot'], [class*='number'], strong, b, .stat")
        texts = [await e.inner_text() for e in elements]
        nums = [t.strip() for t in texts if t.strip().isdigit()]
        if len(nums) >= 2:
            your_lot = int(nums[0])
            current_lot = int(nums[1])
        elif len(nums) == 1:
            your_lot = int(nums[0])
    except Exception as exc:
        logger.warning("Could not extract lot numbers: %s", exc)
    return your_lot, current_lot


async def _extract_status_text(page) -> str:
    try:
        body = await page.inner_text("body")
        lines = [" ".join(line.strip().split()) for line in body.splitlines() if line.strip()]
        for line in lines:
            if _text_says_not_ready(line):
                return line
        for line in lines:
            normalized = _normalize_status_text(line)
            if _text_says_ready(line) and "check if your tie card is ready" not in normalized:
                return line
        for line in lines:
            normalized = _normalize_status_text(line)
            if len(line) < 120 and ("left" in normalized or "almost" in normalized):
                return line
    except Exception:
        pass
    return ""


def _header_says_ready(header: str) -> bool:
    return _text_says_ready(header)


def _normalize_status_text(text: str) -> str:
    return " ".join(str(text).strip().casefold().split())


def _text_says_not_ready(text: str) -> bool:
    normalized = _normalize_status_text(text)
    return any(marker in normalized for marker in NEGATIVE_READY_MARKERS)


def _text_says_ready(text: str) -> bool:
    normalized = _normalize_status_text(text)
    if _text_says_not_ready(normalized):
        return False
    return any(marker in normalized for marker in POSITIVE_READY_MARKERS)


def _infer_readiness(
    raw_header: str,
    status_text: str,
    your_lot: int,
    current_lot: int,
    configured_lot: int,
    configured_year: int | None = None,
    your_lot_year: int | None = None,
    current_lot_year: int | None = None,
) -> bool:
    combined_text = " ".join(part for part in (raw_header, status_text) if part)
    if _text_says_not_ready(combined_text):
        return False
    if _header_says_ready(raw_header) or _text_says_ready(status_text):
        return True

    reference_lot = your_lot if your_lot > 0 else configured_lot
    if reference_lot <= 0 or current_lot <= 0:
        return False
    reference_year = your_lot_year if your_lot_year is not None else configured_year
    if (
        reference_year is not None
        and current_lot_year is not None
        and current_lot_year != reference_year
    ):
        return False
    return current_lot > reference_lot


async def _save_snapshot(page) -> str | None:
    try:
        SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        path = SNAPSHOTS_DIR / f"{ts}.png"
        await page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception as exc:
        logger.warning("Could not save snapshot: %s", exc)
        return None


async def create_browser():
    if async_playwright is None:
        raise RuntimeError("playwright is not installed")
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(headless=True)
    return pw, browser
