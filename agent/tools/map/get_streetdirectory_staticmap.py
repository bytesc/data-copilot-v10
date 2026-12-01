# Dependency: playwright + a browser. Manual install:
#
#   pip install playwright
#   # Windows, install bundled Chromium:
#   python -m playwright install chromium
#   # Linux (Ubuntu/Debian), install bundled Chromium + system libs:
#   python3 -m playwright install --with-deps chromium
#   # Linux, optional: install system Google Chrome instead (auto-detected):
#   wget -q -O /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
#   sudo apt install -y /tmp/chrome.deb
#
#
# In Docker this is handled by docker/Dockerfile.backend automatically.
import io
from typing import List, Optional

from PIL import Image

try:  # POSIX only; Windows has no RLIMIT_AS.
    import resource
except ImportError:  # pragma: no cover - Windows
    resource = None

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:
    HAS_PLAYWRIGHT = False

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _lift_address_space_limit():
    """Raise the soft RLIMIT_AS so Chromium can start inside the code sandbox.

    The sandbox child caps RLIMIT_AS at ``code_exec.max_memory_mb`` (see
    ``sandbox/limits.py``). Chromium reserves a huge *virtual* address space
    (V8/PartitionAlloc cages) far beyond that cap and dies at launch with
    ``FATAL:partition_address_space.cc`` -> Playwright ``TargetClosedError``.
    The sandbox leaves the HARD limit unlimited, so lift the SOFT limit for the
    browser and return the previous value for restoration. No-op when
    ``resource`` is unavailable or the limit is already unlimited.
    """
    if resource is None:
        return None
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if soft != resource.RLIM_INFINITY:
            resource.setrlimit(resource.RLIMIT_AS, (resource.RLIM_INFINITY, hard))
            return soft
    except (ValueError, OSError):
        pass
    return None


def _restore_address_space_limit(soft):
    """Restore RLIMIT_AS to the value captured by ``_lift_address_space_limit``."""
    if resource is None or soft is None:
        return
    try:
        resource.setrlimit(resource.RLIMIT_AS, (soft, resource.RLIM_INFINITY))
    except (ValueError, OSError):
        pass


def _launch_browser(p):
    try:
        return p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        return p.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )


def get_streetdirectory_static_map_func(
        urls: Optional[List[str]] = None,
        width: int = 800,
        height: int = 600,
) -> List[bytes]:
    """Render StreetDirectory location pages into PNG images with a headless browser.

    Opens each location page URL in headless Chrome (Playwright, system Chrome),
    waits for the map tiles inside #drag_map to load, and screenshots just the
    map element. Returns one PNG byte string per URL.
    """
    if not HAS_PLAYWRIGHT:
        raise RuntimeError(
            "playwright is not installed, please install it with: pip install playwright"
        )
    if not urls:
        urls = []
    urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()]

    results: List[bytes] = []
    saved_as = _lift_address_space_limit()
    try:
        with sync_playwright() as p:
            browser = _launch_browser(p)
            try:
                context = browser.new_context(
                    viewport={"width": max(width, 400), "height": max(height, 300)},
                    device_scale_factor=1,
                    user_agent=USER_AGENT,
                )
                for url in urls:
                    page = context.new_page()
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=45000)
                        page.wait_for_timeout(4000)
                        try:
                            page.wait_for_function(
                                """() => {
                                    const map = document.getElementById('drag_map');
                                    if (!map) return false;
                                    const imgs = Array.from(map.querySelectorAll('img'));
                                    return imgs.length > 0 &&
                                           imgs.some(i => i.complete && i.naturalWidth > 0);
                                }""",
                                timeout=20000,
                            )
                        except Exception:
                            pass
                        page.wait_for_timeout(2500)
                        el = page.query_selector("#drag_map")
                        if el is None:
                            continue
                        png = el.screenshot()
                        img = Image.open(io.BytesIO(png)).convert("RGB")
                        if img.size[0] > width or img.size[1] > height:
                            left = (img.size[0] - width) // 2
                            top = (img.size[1] - height) // 2
                            img = img.crop((left, top, left + width, top + height))
                        buf = io.BytesIO()
                        img.save(buf, format="PNG")
                        results.append(buf.getvalue())
                    finally:
                        page.close()
            finally:
                browser.close()
    finally:
        _restore_address_space_limit(saved_as)
    return results
