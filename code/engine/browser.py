"""Live Playwright browser lifecycle manager kept strictly outside LangGraph checkpoints."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright


class BrowserManager:
    """Manages a single isolated Chromium browser context for one bot run/account."""

    def __init__(
        self,
        *,
        headless: bool = False,
        element_timeout_ms: int = 60_000,
        navigation_timeout_ms: int = 120_000,
        allowed_domains: list[str] | None = None,
        user_data_dir: Path | None = None,
    ) -> None:
        self.headless = headless
        self.element_timeout_ms = element_timeout_ms
        self.navigation_timeout_ms = navigation_timeout_ms
        self.allowed_domains = [d.lower() for d in (allowed_domains or [])]
        self.user_data_dir = user_data_dir

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    @property
    def is_started(self) -> bool:
        return self._page is not None and not self._page.is_closed()

    @property
    def page(self) -> Page:
        if self._page is None or self._page.is_closed():
            raise RuntimeError("Browser session is not active.")
        return self._page

    def start(self) -> Page:
        """Start Playwright and create a fresh isolated BrowserContext for this run/account."""
        if self.is_started:
            return self.page

        self._playwright = sync_playwright().start()
        if self.user_data_dir is not None:
            self.user_data_dir.mkdir(parents=True, exist_ok=True)
            if not self.headless:
                try:
                    self._context = self._playwright.chromium.launch_persistent_context(
                        user_data_dir=str(self.user_data_dir),
                        headless=False,
                        channel="chrome",
                        accept_downloads=True,
                        viewport={"width": 1440, "height": 900},
                    )
                except Exception:
                    self._context = self._playwright.chromium.launch_persistent_context(
                        user_data_dir=str(self.user_data_dir),
                        headless=False,
                        accept_downloads=True,
                        viewport={"width": 1440, "height": 900},
                    )
            else:
                self._context = self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.user_data_dir),
                    headless=True,
                    accept_downloads=True,
                    viewport={"width": 1440, "height": 900},
                )
            pages = self._context.pages
            self._page = pages[0] if pages else self._context.new_page()
            for extra_page in pages[1:]:
                try:
                    extra_page.close()
                except Exception:
                    pass
        else:
            if not self.headless:
                try:
                    self._browser = self._playwright.chromium.launch(
                        headless=False, channel="chrome"
                    )
                except Exception:
                    self._browser = self._playwright.chromium.launch(headless=False)
            else:
                self._browser = self._playwright.chromium.launch(headless=True)
            self._context = self._browser.new_context(
                accept_downloads=True,
                viewport={"width": 1440, "height": 900},
            )
            self._page = self._context.new_page()

        self._page.set_default_timeout(self.element_timeout_ms)
        self._page.set_default_navigation_timeout(self.navigation_timeout_ms)
        return self._page

    def assert_url_allowed(self, url: str) -> None:
        """Ensure target navigation URL stays within configured allowed_domains."""
        if not self.allowed_domains:
            return
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            raise RuntimeError(f"Disallowed URL scheme '{parsed.scheme}' for URL: {url}")
        host = (parsed.hostname or "").lower()
        if not is_domain_allowed(host, self.allowed_domains):
            raise RuntimeError(
                f"Navigation to host '{host}' is not permitted. "
                f"Allowed domains: {', '.join(self.allowed_domains)}."
            )

    def close(self) -> None:
        """Cleanly close page, isolated context, browser, and Playwright."""
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        self._page = None


def is_domain_allowed(host: str, allowed_domains: list[str]) -> bool:
    """Return True if host matches an allowed domain exactly or as a subdomain."""
    normalized_host = host.strip().lower()
    if not normalized_host:
        return False
    for domain in allowed_domains:
        d = domain.strip().lower()
        if normalized_host == d or normalized_host.endswith(f".{d}"):
            return True
    return False
