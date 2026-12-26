import asyncio
import random
import re
import time
import urllib3
import warnings
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

import config
from erp.captcha_solver import solve_captcha, solve_captcha_async
from security import backend_throttle

# We use verify=False because the reference backend does, and some university ERP
# certificates can cause issues. Suppress the noisy warning.
warnings.filterwarnings("ignore", message="Unverified HTTPS request")
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


BASE_URL = config.ERP_BASE_URL
LOGIN_URL = f"{BASE_URL}/index.php?r=site%2Flogin"


def _get_headers() -> dict:
    """Return browser-like headers similar to the reference backend."""
    chrome_versions = ["124.0.0.0", "125.0.0.0", "126.0.0.0"]
    selected_version = random.choice(chrome_versions)
    major = selected_version.split(".")[0]

    return {
        "User-Agent": (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{selected_version} Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "en-IN,en-GB;q=0.9,en-US;q=0.8",
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "Connection": "keep-alive",
        "Cache-Control": "max-age=0",
        "Sec-Ch-Ua": f'"Google Chrome";v="{major}", "Chromium";v="{major}", "Not-A.Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }


def _extract_csrf(html: str) -> str:
    """Extract the Yii CSRF token from HTML."""
    m = re.search(r'name="csrf-token"\s+content="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r'<input[^>]+name="_csrf"[^>]+value="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r'<input[^>]+value="([^"]+)"[^>]+name="_csrf"', html)
    if m:
        return m.group(1)
    return ""


def _collect_cookies(response: httpx.Response, base: dict) -> dict:
    """Merge Set-Cookie headers into a cookie jar."""
    merged = dict(base)
    for header_val in response.headers.get_list("set-cookie"):
        part = header_val.split(";")[0].strip()
        if "=" in part:
            k, v = part.split("=", 1)
            merged[k.strip()] = v.strip()
    return merged


def _is_login_failed(response: httpx.Response) -> bool:
    """Detect whether the ERP returned the login page (login failed or expired)."""
    url_str = str(response.url)
    if "site%2Flogin" in url_str or "site/login" in url_str:
        return True
    text = response.text
    if "LoginForm[username]" in text or "LoginForm[password]" in text:
        return True
    if "<h4" in text and "Login" in text:
        return True
    return False


async def _follow_redirects(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    cookies: dict,
    timeout: int = 30,
    **kwargs,
) -> tuple[httpx.Response, dict]:
    """Follow redirects manually while collecting cookies."""
    current_url = url
    current_cookies = dict(cookies)
    max_redirects = 10

    for _ in range(max_redirects):
        if method == "POST":
            resp = await client.post(
                current_url,
                cookies=current_cookies,
                follow_redirects=False,
                timeout=timeout,
                **kwargs,
            )
        else:
            resp = await client.get(
                current_url,
                cookies=current_cookies,
                follow_redirects=False,
                timeout=timeout,
                **kwargs,
            )

        current_cookies = _collect_cookies(resp, current_cookies)

        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location", "")
            if not location:
                break

            parsed = urlparse(current_url)
            if location.startswith("/"):
                location = f"{parsed.scheme}://{parsed.netloc}{location}"
            elif not location.startswith("http"):
                location = f"{BASE_URL}/{location.lstrip('/')}"

            # Fix possible http-over-https mangling.
            if location.startswith("http://newerp.kluniversity.in:443"):
                location = location.replace(
                    "http://newerp.kluniversity.in:443",
                    "https://newerp.kluniversity.in",
                )
            elif location.startswith("http://newerp.kluniversity.in"):
                location = location.replace(
                    "http://newerp.kluniversity.in",
                    "https://newerp.kluniversity.in",
                )

            current_url = location
            method = "GET"
            kwargs = {}
        else:
            return resp, current_cookies

    return resp, current_cookies


import logging
import os
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)

# Strict per-user AsyncClient instances so cookie jars and pools never leak across students.
# Outpass interactive wizards and stateless timetable/login requests keep separate per-user clients
# so concurrent commands for the same student never clear each other's cookies mid-flow.
_user_clients: dict[int, httpx.AsyncClient] = {}
_timetable_clients: dict[int, httpx.AsyncClient] = {}


def _build_erp_client(timeout: float = 35.0) -> httpx.AsyncClient:
    """Create a fresh httpx.AsyncClient configured for ERP requests."""
    verify_ssl = os.getenv("ERP_VERIFY_SSL", "false").lower() in ("true", "1", "yes")
    return httpx.AsyncClient(
        verify=verify_ssl,
        timeout=timeout,
        limits=httpx.Limits(max_keepalive_connections=10, max_connections=15, keepalive_expiry=120.0),
        http2=False,
        follow_redirects=False,
    )


def _get_or_create_client(pool: dict[int, httpx.AsyncClient], user_id: int, timeout: float) -> httpx.AsyncClient:
    uid = int(user_id)
    client = pool.get(uid)
    if client is None or client.is_closed:
        client = _build_erp_client(timeout=timeout)
        pool[uid] = client
    return client


def _pop_and_close_client(pool: dict[int, httpx.AsyncClient], uid: int) -> None:
    client = pool.pop(uid, None)
    if client is None:
        return
    try:
        client.cookies.clear()
    except Exception:
        pass
    if not client.is_closed:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(client.aclose())
        except RuntimeError:
            pass


def get_erp_client_for_user(user_id: Optional[int] = None, timeout: float = 35.0) -> httpx.AsyncClient:
    """
    Return an isolated AsyncClient dedicated to the given Telegram user.
    When user_id is None, returns a brand-new unshared AsyncClient.
    """
    if user_id is None:
        return _build_erp_client(timeout=timeout)
    return _get_or_create_client(_user_clients, int(user_id), timeout)


def reset_user_client(user_id: int) -> None:
    """Clear cookies, remove, and close all dedicated AsyncClients for a specific user."""
    if user_id is None:
        return
    uid = int(user_id)
    _pop_and_close_client(_user_clients, uid)
    _pop_and_close_client(_timetable_clients, uid)


def get_erp_client(timeout: float = 30.0) -> httpx.AsyncClient:
    """Return a fresh isolated AsyncClient for callers without user_id context."""
    return _build_erp_client(timeout=timeout)


@asynccontextmanager
async def _erp_client_ctx(user_id: Optional[int] = None, timeout: float = 35.0):
    """
    Yield an isolated AsyncClient with a clean cookie jar before and after requests.
    Anonymous/friend calls (user_id is None) use an ephemeral client closed on exit.
    """
    if user_id is not None:
        client = _get_or_create_client(_timetable_clients, int(user_id), timeout=timeout)
        client.cookies.clear()
        try:
            yield client
        finally:
            client.cookies.clear()
    else:
        client = _build_erp_client(timeout=timeout)
        try:
            yield client
        finally:
            client.cookies.clear()
            await client.aclose()


def verify_erp_student_identity(html: str, expected_username: Optional[str]) -> bool:
    """
    Verify that authenticated ERP HTML does not belong to a different student ID.
    Checks both navbar student badges (<span class="text-elipse">) and 10-digit IDs,
    stripping inline data URIs to avoid false matches inside base64 assets.
    """
    if not expected_username or not html:
        return True
    expected = str(expected_username).strip()
    if not expected:
        return True

    clean_html = re.sub(r'data:[^"\'\s>]+', "", html)
    badge_ids = {
        match.strip()
        for match in re.findall(
            r'<span[^>]*class="[^"]*text-elipse[^"]*"[^>]*>\s*([^<\s]+)\s*</span>',
            clean_html,
            re.IGNORECASE,
        )
        if re.fullmatch(r"\d{7,12}", match.strip())
    }
    found_ids = set(re.findall(r"\b2\d{9}\b", clean_html)) | badge_ids
    if not found_ids:
        return True
    return expected in found_ids


async def auto_login(username: str, password: str, user_id: Optional[int] = None, priority: int = 1) -> dict:
    """
    Log in to the ERP automatically using a strictly isolated per-user or ephemeral HTTP client.
    Returns a dict with verified PHPSESSID cookies and the logged-in page response.
    """
    headers = _get_headers()

    from workload import workload_manager
    async with workload_manager.erp_gate.priority_slot(priority=priority):
        async with _erp_client_ctx(user_id, timeout=30.0) as client:
            # Step 1: GET login page to collect CSRF and initial cookies.
            res, cookies = await _follow_redirects(client, "GET", LOGIN_URL, {}, headers=headers, timeout=30)
            res.raise_for_status()

            csrf = _extract_csrf(res.text)
            if not csrf:
                raise RuntimeError("CSRF token not found on login page.")

            # Step 2: Fetch and solve CAPTCHA directly using session cookies.
            captcha_url = f"{BASE_URL}/index.php?r=site%2Fcaptcha&v={random.random()}"
            captcha_headers = dict(headers)
            captcha_headers["Referer"] = LOGIN_URL
            captcha_headers["Sec-Fetch-Dest"] = "image"
            captcha_headers["Sec-Fetch-Mode"] = "no-cors"
            captcha_headers["Sec-Fetch-Site"] = "same-origin"

            captcha_res = await client.get(
                captcha_url,
                cookies=cookies,
                headers=captcha_headers,
                timeout=15,
            )
            captcha_res.raise_for_status()
            cookies = _collect_cookies(captcha_res, cookies)

            captcha_bytes = captcha_res.content
            captcha_code = await solve_captcha_async(captcha_bytes)

            # Step 3: Submit credentials + solved CAPTCHA.
            submit_headers = dict(headers)
            submit_headers["Content-Type"] = "application/x-www-form-urlencoded"
            submit_headers["Referer"] = LOGIN_URL
            submit_headers["Sec-Fetch-Site"] = "same-origin"

            payload = {
                "_csrf": csrf,
                "LoginForm[username]": username.strip(),
                "LoginForm[password]": password,
                "LoginForm[captcha]": captcha_code,
                "LoginForm[verifyCode]": captcha_code,
            }

            await asyncio.sleep(random.uniform(0.05, 0.15))

            response, final_cookies = await _follow_redirects(
                client, "POST", LOGIN_URL, cookies, data=payload, headers=submit_headers, timeout=30
            )
            response.raise_for_status()

            if _is_login_failed(response):
                if "incorrect" in response.text.lower() or "invalid" in response.text.lower():
                    raise RuntimeError(
                        "ERP rejected the login. Check username, password, or CAPTCHA."
                    )
                raise RuntimeError("ERP login failed (returned login page).")

            if not final_cookies.get("PHPSESSID"):
                raise RuntimeError("ERP login did not return an isolated PHPSESSID cookie.")

            if not verify_erp_student_identity(response.text, username):
                logger.warning(
                    "Identity mismatch during auto_login for user_id=%s expected=%s",
                    user_id,
                    username.strip(),
                )
                raise RuntimeError("ERP login returned a session for a different student.")

            final_csrf = _extract_csrf(response.text) or csrf

            return {
                "cookies": final_cookies,
                "csrf_token": final_csrf,
                "response": response,
            }


async def fetch_timetable(
    cookies: dict,
    csrf_token: str,
    academic_year_code: str = "",
    semester_id: str = "",
    user_id: Optional[int] = None,
    priority: int = 1,
    metric: Optional[Any] = None,
) -> str:
    """
    Fetch the live timetable HTML using the authenticated session over the warm persistent HTTP pool.
    Guarantees strict per-user cookie isolation with 0ms SSL handshake overhead.
    """
    headers = _get_headers()
    headers["Referer"] = (
        f"{BASE_URL}/index.php?r=timetables%2Funiversitymasteracademictimetableview%2Findexstudentindisearch"
    )
    headers["Sec-Fetch-Site"] = "same-origin"

    # Explicit cookie header to guarantee only this user's cookies are sent
    req_cookies = dict(cookies)
    for key in ("_csrf", "kl_erp_device_id"):
        if key in req_cookies:
            from urllib.parse import unquote
            req_cookies[key] = unquote(req_cookies[key])

    tt_url = f"{BASE_URL}/index.php?r=timetables%2Funiversitymasteracademictimetableview%2Findividualstudenttimetableget"
    if academic_year_code:
        tt_url += f"&UniversityMasterAcademicTimetableView%5Bacademicyear%5D={academic_year_code}"
    if semester_id:
        tt_url += f"&UniversityMasterAcademicTimetableView%5Bsemesterid%5D={semester_id}"

    from workload import workload_manager
    t0 = time.perf_counter()
    async with workload_manager.erp_gate.priority_slot(priority=priority):
        if metric:
            metric.gate_wait_ms = (time.perf_counter() - t0) * 1000.0
        async with _erp_client_ctx(user_id, timeout=35.0) as client:
            t_req = time.perf_counter()
            response, _ = await _follow_redirects(
                client, "GET", tt_url, req_cookies, headers=headers, timeout=35.0
            )
            if metric:
                metric.erp_latency_ms = (time.perf_counter() - t_req) * 1000.0
                metric.request_latency_ms = metric.erp_latency_ms
            response.raise_for_status()

            if _is_login_failed(response):
                raise RuntimeError("ERP session expired or login required.")

            return response.text


async def fetch_course_catalog(
    cookies: dict,
    academic_year_code: str = "",
    semester_id: str = "",
    user_id: Optional[int] = None,
    priority: int = 1,
) -> dict[str, str]:
    """
    Fetch {course_code: formatted_course_title} for the given academic year and semester
    from ERP's student course handouts page using the authenticated session.
    """
    from parser.timetable import parse_course_catalog_html
    from workload import workload_manager

    handouts_url = (
        f"{BASE_URL}/index.php?r=studentinfo%2Fstudentcoursemappingmasterinfoview%2Fgetstudentcourseshandouts"
    )
    headers = _get_headers()
    headers["Referer"] = config.ERP_TIMETABLE_REFERER_URL
    headers["Sec-Fetch-Site"] = "same-origin"

    async with workload_manager.erp_gate.priority_slot(priority=priority):
        async with _erp_client_ctx(user_id, timeout=25.0) as client:
            res, fresh_cookies = await _follow_redirects(
                client, "GET", handouts_url, dict(cookies), headers=headers, timeout=25
            )
            res.raise_for_status()
            if _is_login_failed(res):
                raise RuntimeError("ERP session expired or login required.")

            form_csrf_match = re.search(
                r'id="acy_sem_form_stude".*?<input[^>]+name="_csrf"[^>]+value="([^"]+)"',
                res.text,
                re.IGNORECASE | re.DOTALL,
            )
            csrf = form_csrf_match.group(1) if form_csrf_match else _extract_csrf(res.text)
            if not csrf:
                return {}

            ay = academic_year_code or config.ERP_ACADEMIC_YEAR
            sem = semester_id or config.ERP_SEMESTER_ID
            if not ay or not sem:
                return {}

            payload = {
                "_csrf": csrf,
                "DynamicModel[academicyear]": str(ay),
                "DynamicModel[semester]": str(sem),
            }
            post_headers = dict(headers)
            post_headers["Content-Type"] = "application/x-www-form-urlencoded"
            post_headers["Referer"] = handouts_url
            post_headers["Origin"] = BASE_URL

            post_res, _ = await _follow_redirects(
                client, "POST", handouts_url, fresh_cookies, data=payload, headers=post_headers, timeout=25
            )
            post_res.raise_for_status()
            return parse_course_catalog_html(post_res.text)
