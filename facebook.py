"""Browser-based Facebook publisher using an existing authenticated session."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from config import Settings


class FacebookSessionExpiredError(RuntimeError):
    """The saved browser session can no longer authenticate to Facebook."""


class FacebookPublishUncertainError(RuntimeError):
    """Facebook may have accepted the click, so blindly retrying is unsafe."""


@dataclass(frozen=True, slots=True)
class PublishEvidence:
    permalink: str
    post_id: str
    publicly_visible: bool


BeforePublish = Callable[[set[str]], None]


COMPOSER_PROMPT = re.compile(
    r"(what(?:'|’)?s on your mind|create (?:a )?post|write (?:a )?post|write something|"
    r"بماذا تفكر|بم تفكر|إنشاء منشور|انشاء منشور|اكتب منشور|اكتب شيئًا|اكتب شيئا)",
    re.IGNORECASE,
)
PUBLISH_ACTION = re.compile(r"^\s*(post|publish|share|نشر|مشاركة)\s*$", re.IGNORECASE)
NEXT_ACTION = re.compile(r"^\s*(next|continue|التالي|متابعة)\s*$", re.IGNORECASE)
MEDIA_ACTION = re.compile(
    r"(photo|video|media|upload|add photos|add video|صورة|فيديو|وسائط|تحميل)",
    re.IGNORECASE,
)
SWITCH_PROFILE_ACTION = re.compile(r"^\s*(switch now|switch profile|تبديل الآن|تبديل الملف الشخصي)\s*$", re.IGNORECASE)
DISMISS_ACTION = re.compile(
    r"^\s*(not now|later|close|cancel|ok|got it|discard|don(?:'|’)t save|"
    r"ليس الآن|لاحقًا|إغلاق|إلغاء|حسنًا|حسنا|موافق|تجاهل|عدم الحفظ)\s*$",
    re.IGNORECASE,
)
CONFIRMATION_TEXT = re.compile(
    r"(are you sure|confirm|publish now|post now|هل أنت متأكد|تأكيد|النشر الآن|نشر الآن)",
    re.IGNORECASE,
)
ORIGINAL_POST_ACTION = re.compile(
    r"^\s*(publish (?:the )?original post|post (?:the )?original|"
    r"publish without boost|نشر المنشور الأصلي|نشر المنشور كما هو)\s*$",
    re.IGNORECASE,
)


class FacebookPublishingStageError(RuntimeError):
    """A UI failure annotated with the exact publishing stage."""

    def __init__(self, stage: str, reason: str) -> None:
        self.stage = stage
        super().__init__(f"Facebook publishing failed during {stage}: {reason}")


class FacebookPublisher:
    def __init__(self, settings: Settings, logger: logging.Logger) -> None:
        self.settings = settings
        self.logger = logger
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._pages: dict[str, Page] = {}
        self._storage_state_path: str | None = None
        self._profile_switched = False

    async def start(self) -> None:
        if not self.settings.facebook_storage_state.is_file():
            raise FileNotFoundError(f"Facebook session not found: {self.settings.facebook_storage_state}")
        self._storage_state_path = str(self.settings.facebook_storage_state)
        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(headless=self.settings.headless)
            self._context = await self._browser.new_context(
                storage_state=self._storage_state_path, locale="ar",
            )
            await self._validate_session()
        except Exception:
            await self.close()
            raise
        self.logger.info("Facebook browser session started")

    async def close(self) -> None:
        context, browser, playwright = self._context, self._browser, self._playwright
        self._context = self._browser = self._playwright = None
        self._profile_switched = False
        self._pages.clear()
        for resource, closer in ((context, "close"), (browser, "close"), (playwright, "stop")):
            if resource is None:
                continue
            try:
                await getattr(resource, closer)()
            except PlaywrightError:
                self.logger.debug("Ignoring Playwright cleanup failure", exc_info=True)

    async def publish_destination(
        self,
        destination_url: str,
        text: str,
        media: list[Path],
        *,
        before_publish: BeforePublish | None = None,
    ) -> PublishEvidence:
        if destination_url not in self.settings.facebook_destinations:
            raise ValueError(f"Unknown Facebook destination: {destination_url}")
        if not self._context or not self._browser or not self._browser.is_connected():
            self.logger.warning("Facebook browser is unavailable; restarting it")
            await self.close()
            await self.start()
        try:
            return await self._publish(
                destination_url,
                text,
                media,
                before_publish=before_publish,
            )
        except PlaywrightError as exc:
            if any(marker in str(exc).lower() for marker in ("target page, context or browser has been closed", "browser has been closed")):
                self.logger.warning("Facebook browser crashed; recovering before retry")
                await self.close()
                await self.start()
            elif destination_url in self._pages:
                self.logger.debug("Discarding failed Facebook page for %s", destination_url)
                await self._discard_page(destination_url)
            raise
        finally:
            if self._profile_switched:
                await self._restore_saved_profile()

    async def reconcile_destination(
        self,
        destination_url: str,
        text: str,
        media: list[Path],
        *,
        baseline: set[str],
        started_at: float,
    ) -> PublishEvidence | None:
        """Resolve a crash/timeout after Publish without risking a duplicate click."""
        del media, started_at  # The durable baseline and rendered post are authoritative.
        page = await self._page_for(destination_url)
        return await self._find_published_post(
            page,
            destination_url,
            text,
            baseline,
            timeout=45_000,
        )

    async def _restore_saved_profile(self) -> None:
        """Restore the storage-state identity after temporarily assuming a Page."""
        if not self._browser or not self._storage_state_path:
            self._profile_switched = False
            return
        context, self._context = self._context, None
        self._pages.clear()
        try:
            if context is not None:
                await context.close()
            self._context = await self._browser.new_context(
                storage_state=self._storage_state_path,
                locale="ar",
            )
            self.logger.info("Restored the saved Facebook profile after Page publishing")
        finally:
            self._profile_switched = False

    async def _discard_page(self, destination_url: str) -> None:
        page = self._pages.pop(destination_url, None)
        if page is None or page.is_closed():
            return
        try:
            await page.close()
        except PlaywrightError:
            self.logger.debug("Could not close failed Facebook page", exc_info=True)

    async def _dismiss_transient_popups(self, page: Page) -> None:
        """Dismiss only known, non-destructive Facebook interruption dialogs."""
        dialogs = page.get_by_role("dialog")
        for index in range(min(await dialogs.count(), 10)):
            dialog = dialogs.nth(index)
            try:
                if not await dialog.is_visible():
                    continue
                text = (await dialog.inner_text()).strip()
                # A composer is intentional and must never be dismissed here.
                if COMPOSER_PROMPT.search(text):
                    continue
                button = dialog.get_by_role("button", name=DISMISS_ACTION)
                for button_index in range(min(await button.count(), 10)):
                    candidate = button.nth(button_index)
                    if await candidate.is_visible() and await candidate.is_enabled():
                        self.logger.info("Dismissing transient Facebook popup")
                        await candidate.click()
                        break
            except PlaywrightError:
                continue

    async def _confirm_publish_if_requested(self, page: Page) -> None:
        """Confirm an explicit post confirmation dialog, never an arbitrary popup."""
        # Facebook Pages can spend several seconds processing the initial click
        # before showing a separate promotion dialog.  Re-clicking the original
        # composer button while it says "Publishing" leaves that dialog pending.
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            dialogs = page.get_by_role("dialog")
            for index in range(min(await dialogs.count(), 10)):
                dialog = dialogs.nth(index)
                try:
                    if not await dialog.is_visible():
                        continue
                    is_original_composer = await dialog.evaluate(
                        """dialog => {
                            const root = window.__blueSysPublishMonitor?.root;
                            return dialog === root || dialog.contains(root);
                        }"""
                    )
                    if is_original_composer:
                        continue
                    text = (await dialog.inner_text()).strip()
                    confirm = dialog.get_by_role("button", name=ORIGINAL_POST_ACTION)
                    if not await confirm.count() and CONFIRMATION_TEXT.search(text):
                        confirm = dialog.get_by_role("button", name=PUBLISH_ACTION)
                    if not await confirm.count() and CONFIRMATION_TEXT.search(text):
                        confirm = dialog.get_by_role(
                            "button",
                            name=re.compile(r"^\s*(confirm|ok|تأكيد|موافق)\s*$", re.IGNORECASE),
                        )
                    for button_index in range(min(await confirm.count(), 5)):
                        candidate = confirm.nth(button_index)
                        if await candidate.is_visible() and await candidate.is_enabled():
                            self.logger.info("Confirming Facebook publication dialog")
                            await candidate.click()
                            return
                except PlaywrightError:
                    continue
            monitor_closed = await page.evaluate(
                """() => {
                    const root = window.__blueSysPublishMonitor?.root;
                    if (!root?.isConnected) return true;
                    const box = root.getBoundingClientRect();
                    const style = getComputedStyle(root);
                    return !box.width || !box.height ||
                        style.display === "none" || style.visibility === "hidden";
                }"""
            )
            if monitor_closed:
                return
            await asyncio.sleep(0.1)

    async def _validate_session(self) -> None:
        """Validate the saved session once, before the relay starts consuming Telegram."""
        page = await self._page_for(self.settings.facebook_destinations[0])
        await page.goto(self.settings.facebook_destinations[0], wait_until="domcontentloaded", timeout=60_000)
        if "login" in page.url or await page.locator('input[name="email"]').count():
            raise FacebookSessionExpiredError("Facebook session is expired; recreate storage_state.json")

    async def _first_visible(
        self,
        page: Page,
        candidates: list[tuple[str, Locator]],
        description: str,
        *,
        timeout: int = 15_000,
        editable: bool = False,
        enabled: bool = False,
    ) -> Locator:
        """Poll layered locator strategies without spending the timeout on one selector."""
        deadline = time.monotonic() + timeout / 1_000
        while time.monotonic() < deadline:
            for strategy, locator in candidates:
                try:
                    count = min(await locator.count(), 20)
                    for index in range(count):
                        candidate = locator.nth(index)
                        if not await candidate.is_visible():
                            continue
                        if enabled and not await candidate.is_enabled():
                            continue
                        if editable and not await candidate.evaluate(
                            """element => {
                                const tag = element.tagName.toLowerCase();
                                const editable = element.isContentEditable || tag === "textarea" ||
                                    (tag === "input" && !["search", "hidden", "file"].includes(element.type));
                                const identity = [
                                    element.getAttribute("aria-label"),
                                    element.getAttribute("placeholder"),
                                    element.getAttribute("data-placeholder"),
                                    element.getAttribute("aria-placeholder"),
                                    element.getAttribute("role"),
                                ].filter(Boolean).join(" ").toLowerCase();
                                const unrelated = /(search|comment|message|بحث|تعليق|رسالة)/.test(identity);
                                return editable && !unrelated;
                            }"""
                        ):
                            continue
                        self.logger.debug("Facebook %s discovered via %s", description, strategy)
                        return candidate
                except PlaywrightError:
                    continue
            await asyncio.sleep(0.2)
        strategies = ", ".join(strategy for strategy, _ in candidates)
        raise RuntimeError(f"Could not discover a visible Facebook {description}; tried: {strategies}")

    def _composer_candidates(self, page: Page) -> list[tuple[str, Locator]]:
        candidates = [
            ("named composer dialog textbox", page.get_by_role("dialog").filter(
                has_text=re.compile(r"(create (?:a )?post|إنشاء منشور|انشاء منشور)", re.IGNORECASE)
            ).get_by_role("textbox")),
            ("dialog role textbox", page.get_by_role("dialog").get_by_role("textbox")),
            ("textbox accessible name", page.get_by_role("textbox", name=COMPOSER_PROMPT)),
            ("composer placeholder", page.get_by_placeholder(COMPOSER_PROMPT)),
            ("aria-label or data-placeholder", page.locator(
                '[contenteditable="true"][aria-label*="mind" i], '
                '[contenteditable="true"][aria-label*="تفكر"], '
                '[contenteditable="true"][data-placeholder*="mind" i], '
                '[contenteditable="true"][data-placeholder*="تفكر"], '
                '[contenteditable="true"][aria-placeholder*="mind" i], '
                '[contenteditable="true"][aria-placeholder*="تفكر"], '
                'textarea[aria-label*="post" i], textarea[aria-label*="منشور"]'
            )),
        ]
        candidates.extend(
            (f"configured composer selector {selector}", page.locator(selector))
            for selector in self.settings.composer_selectors
        )
        candidates.extend([
            ("visible role textbox", page.get_by_role("textbox")),
            ("visible contenteditable", page.locator(
                '[contenteditable="true"], [contenteditable="plaintext-only"], textarea'
            )),
        ])
        return candidates

    def _opener_candidates(self, page: Page) -> list[tuple[str, Locator]]:
        candidates = [
            ("button role and accessible name", page.get_by_role("button", name=COMPOSER_PROMPT)),
            ("textbox role and accessible name", page.get_by_role("textbox", name=COMPOSER_PROMPT)),
            ("composer placeholder", page.get_by_placeholder(COMPOSER_PROMPT)),
            ("composer exact aria-label", page.locator(
                '[role="button"][aria-label="Create post" i], '
                "[role=\"button\"][aria-label=\"What's on your mind?\" i], "
                '[role="button"][aria-label="What’s on your mind?" i], '
                '[role="button"][aria-label="إنشاء منشور"], '
                '[role="button"][aria-label="بم تفكر؟"], '
                '[role="button"][aria-label="بماذا تفكر؟"]'
            )),
        ]
        candidates.extend(
            (f"configured opener selector {selector}", page.locator(selector))
            for selector in self.settings.open_composer_selectors
        )
        candidates.extend([
            ("button text discovery", page.locator('button, [role="button"]').filter(has_text=COMPOSER_PROMPT)),
            ("visible text discovery", page.get_by_text(COMPOSER_PROMPT)),
        ])
        return candidates

    async def _discover_composer(self, page: Page, *, timeout: int = 15_000) -> Locator:
        return await self._first_visible(
            page, self._composer_candidates(page), "composer editor", timeout=timeout, editable=True,
        )

    async def _open_composer(self, page: Page) -> Locator:
        try:
            return await self._discover_composer(page, timeout=2_000)
        except RuntimeError:
            try:
                opener = await self._first_visible(
                    page, self._opener_candidates(page), "composer opener", timeout=3_000, enabled=True,
                )
            except RuntimeError as original_error:
                # New Pages may require assuming the Page identity before their
                # own composer exists. This changes only the current browser
                # context; storage_state.json remains untouched.
                try:
                    switch = await self._first_visible(
                        page,
                        [
                            ("switch profile button role", page.get_by_role(
                                "button", name=SWITCH_PROFILE_ACTION
                            )),
                            ("switch profile text button", page.locator(
                                'button, [role="button"]'
                            ).filter(has_text=SWITCH_PROFILE_ACTION)),
                        ],
                        "Page profile switch",
                        timeout=2_000,
                        enabled=True,
                    )
                except RuntimeError:
                    raise original_error
                self.logger.info("Switching to the Facebook Page profile to expose its composer")
                previous_url = page.url
                await switch.click()
                self._profile_switched = True
                await page.wait_for_function(
                    """previousUrl => {
                        const visible = element => {
                            const box = element.getBoundingClientRect();
                            const style = getComputedStyle(element);
                            return box.width > 0 && box.height > 0 &&
                                style.display !== "none" && style.visibility !== "hidden";
                        };
                        const switchButton = [...document.querySelectorAll('button,[role="button"]')]
                            .find(element => /^(switch now|switch profile|تبديل الآن|تبديل الملف الشخصي)$/i
                                .test((element.innerText || element.getAttribute("aria-label") || "").trim()));
                        return location.href !== previousUrl || !switchButton || !visible(switchButton);
                    }""",
                    arg=previous_url,
                    timeout=30_000,
                )
                try:
                    return await self._discover_composer(page, timeout=2_000)
                except RuntimeError:
                    opener = await self._first_visible(
                        page, self._opener_candidates(page), "composer opener", enabled=True,
                    )
            await opener.click()
            return await self._discover_composer(page)

    async def _discover_file_input(
        self,
        page: Page,
        expected_files: int,
        *,
        timeout: int = 5_000,
    ) -> Locator:
        """Rank attached upload controls by composer scope, media intent, and album support."""
        deadline = time.monotonic() + timeout / 1_000
        while time.monotonic() < deadline:
            labelled = page.get_by_label(MEDIA_ACTION)
            inputs = page.locator('input[type="file"]')
            candidates: list[Locator] = []
            for locator in (labelled, inputs):
                for index in range(min(await locator.count(), 50)):
                    candidate = locator.nth(index)
                    try:
                        if await candidate.evaluate(
                            'element => element.tagName === "INPUT" && element.type === "file" && !element.disabled'
                        ):
                            candidates.append(candidate)
                    except PlaywrightError:
                        continue
            best: Locator | None = None
            best_score = -1
            for candidate in candidates:
                score = await candidate.evaluate(
                    """(element, expected) => {
                        const identity = [
                            element.accept, element.name, element.id,
                            element.getAttribute("aria-label"), element.getAttribute("title"),
                        ].filter(Boolean).join(" ").toLowerCase();
                        let score = 0;
                        if (/(image|video|photo|media|صورة|فيديو|وسائط)/.test(identity)) score += 20;
                        if (element.closest('[role="dialog"]')) score += 12;
                        if (element.multiple) score += expected > 1 ? 20 : 3;
                        if (expected > 1 && !element.multiple) score -= 20;
                        return score;
                    }""",
                    expected_files,
                )
                if score > best_score:
                    best, best_score = candidate, score
            supports_multiple = best is not None and await best.evaluate("element => element.multiple")
            if best is not None and (expected_files == 1 or supports_multiple):
                self.logger.debug("Facebook media input discovered dynamically with score=%s", best_score)
                return best
            await asyncio.sleep(0.2)
        detail = " supporting multiple files" if expected_files > 1 else ""
        raise RuntimeError(f"Could not discover a Facebook media upload input{detail}")

    def _media_control_candidates(self, page: Page) -> list[tuple[str, Locator]]:
        return [
            ("dialog media button role", page.get_by_role("dialog").get_by_role(
                "button", name=MEDIA_ACTION
            )),
            ("media button role", page.get_by_role("button", name=MEDIA_ACTION)),
            ("media aria-label", page.locator(
                '[role="button"][aria-label*="photo" i], '
                '[role="button"][aria-label*="video" i], '
                '[role="button"][aria-label*="صورة"], '
                '[role="button"][aria-label*="فيديو"]'
            )),
        ]

    async def _set_media_files(self, page: Page, media: list[Path]) -> None:
        """Prefer the semantic media action and its FileChooser; fall back to ranked inputs."""
        await self._start_upload_monitor(page)
        try:
            control = await self._first_visible(
                page,
                self._media_control_candidates(page),
                "media upload control",
                timeout=2_000,
                enabled=True,
            )
        except RuntimeError:
            control = None

        paths = [str(item) for item in media]
        if control is not None:
            try:
                async with page.expect_file_chooser(timeout=5_000) as chooser_info:
                    await control.click()
                chooser = await chooser_info.value
                await chooser.set_files(paths)
                self.logger.debug("Facebook media selected through semantic FileChooser")
                return
            except PlaywrightTimeoutError:
                self.logger.debug("Media control did not emit FileChooser; inspecting attached inputs")

        file_input = await self._discover_file_input(page, len(media))
        await file_input.set_input_files(paths)
        self.logger.debug("Facebook media selected through dynamically ranked file input")

    async def _start_upload_monitor(self, page: Page) -> None:
        """Observe the visible composer before file selection; never inspect input.files."""
        await page.evaluate(
            """() => {
                window.__blueSysUploadMonitor?.observer?.disconnect();
                const visible = element => {
                    const box = element.getBoundingClientRect();
                    const style = getComputedStyle(element);
                    return box.width > 0 && box.height > 0 &&
                        style.display !== "none" && style.visibility !== "hidden";
                };
                const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
                const initialDialog = dialogs.at(-1) || null;
                const scopes = () => {
                    const current = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
                    return current.length ? current : [document.body];
                };
                const mediaSelector =
                    'img,video,canvas,[role="img"],[style*="background-image"],' +
                    '[aria-label*="remove" i],[aria-label*="edit photo" i],' +
                    '[aria-label*="edit video" i],[aria-label*="إزالة"],' +
                    '[aria-label*="تعديل الصورة"],[aria-label*="تعديل الفيديو"]';
                const mediaElements = () => scopes().flatMap(
                    scope => [...scope.querySelectorAll(mediaSelector)].filter(visible)
                );
                const fingerprint = element => [
                    element.tagName,
                    element.currentSrc || element.src || "",
                    element.getAttribute("aria-label") || "",
                    element.style?.backgroundImage || "",
                    Math.round(element.getBoundingClientRect().width),
                    Math.round(element.getBoundingClientRect().height),
                ].join("|");
                const state = {
                    root: document.body,
                    initialDialog,
                    baseline: new Set(mediaElements().map(fingerprint)),
                    mutations: 0,
                    lastMutation: performance.now(),
                };
                state.observer = new MutationObserver(records => {
                    const relevant = !state.initialDialog || records.some(record =>
                        record.target.closest?.('[role="dialog"]') ||
                        [...record.addedNodes].some(node =>
                            node.nodeType === Node.ELEMENT_NODE &&
                            (node.matches?.('[role="dialog"]') || node.closest?.('[role="dialog"]'))
                        )
                    );
                    if (!relevant) return;
                    state.mutations += 1;
                    state.lastMutation = performance.now();
                });
                state.observer.observe(document.body, {
                    subtree: true, childList: true, attributes: true, characterData: true,
                });
                window.__blueSysUploadMonitor = state;
            }"""
        )

    def _publish_candidates(self, page: Page) -> list[tuple[str, Locator]]:
        candidates = [
            ("dialog button role", page.get_by_role("dialog").get_by_role("button", name=PUBLISH_ACTION)),
            ("button role and accessible name", page.get_by_role("button", name=PUBLISH_ACTION)),
            ("publish aria-label", page.locator(
                'button[aria-label="Post" i], [role="button"][aria-label="Post" i], '
                'button[aria-label="Publish" i], [role="button"][aria-label="Publish" i], '
                'button[aria-label="نشر"], [role="button"][aria-label="نشر"], '
                'button[aria-label="مشاركة"], [role="button"][aria-label="مشاركة"]'
            )),
        ]
        candidates.extend(
            (f"configured publish selector {selector}", page.locator(selector))
            for selector in self.settings.publish_selectors
        )
        candidates.append((
            "visible button text discovery",
            page.locator('button, [role="button"], input[type="submit"]').filter(has_text=PUBLISH_ACTION),
        ))
        return candidates

    async def _discover_publish_button(self, page: Page) -> Locator:
        for step in range(3):
            try:
                return await self._first_visible(
                    page,
                    self._publish_candidates(page),
                    "publish button",
                    timeout=2_000 if step < 2 else 15_000,
                    enabled=True,
                )
            except RuntimeError:
                if step == 2:
                    raise
                next_button = await self._first_visible(
                    page,
                    [
                        ("next button role", page.get_by_role("dialog").get_by_role(
                            "button", name=NEXT_ACTION
                        )),
                        ("next aria-label", page.locator(
                            '[role="button"][aria-label="Next" i], '
                            '[role="button"][aria-label="Continue" i], '
                            '[role="button"][aria-label="التالي"], '
                            '[role="button"][aria-label="متابعة"]'
                        )),
                        ("next button text", page.locator(
                            'button, [role="button"]'
                        ).filter(has_text=NEXT_ACTION)),
                    ],
                    "composer next step",
                    timeout=3_000,
                    enabled=True,
                )
                self.logger.debug("Advancing Facebook's multi-step composer")
                await next_button.click()
        raise AssertionError("unreachable")

    @staticmethod
    def _normalize_text(value: str) -> str:
        return " ".join(value.split())

    @staticmethod
    def _canonicalize_post_url(value: str) -> str:
        parts = urlsplit(value)
        query = parse_qs(parts.query)
        stable_query = ""
        for key in ("story_fbid", "fbid", "id"):
            if query.get(key):
                stable_query = f"{key}={query[key][0]}"
                break
        return urlunsplit((
            parts.scheme or "https",
            parts.netloc or "www.facebook.com",
            parts.path,
            stable_query,
            "",
        ))

    @staticmethod
    def _looks_like_post_url(value: str) -> bool:
        lowered = value.lower()
        return any(marker in lowered for marker in (
            "/posts/", "/permalink/", "story_fbid=", "/photo/?fbid=", "/videos/",
        ))

    @staticmethod
    def _post_id_from_url(value: str) -> str | None:
        parts = urlsplit(value)
        query = parse_qs(parts.query)
        for key in ("story_fbid", "fbid"):
            if query.get(key):
                return query[key][0]
        segments = [segment for segment in parts.path.split("/") if segment]
        for segment in reversed(segments):
            if segment.isdigit():
                return segment
            if segment.startswith("pfbid"):
                return segment
        return None

    async def _matching_post_links(
        self,
        page: Page,
        text: str,
        baseline: set[str],
    ) -> list[str]:
        expected = self._normalize_text(text)
        links: list[str] = []
        articles = page.get_by_role("article")
        for index in range(min(await articles.count(), 20)):
            article = articles.nth(index)
            try:
                if not await article.is_visible():
                    continue
                article_text = self._normalize_text(await article.inner_text())
                if expected and expected not in article_text:
                    continue
                if re.search(r"\b(draft|pending|hidden)\b|مسودة|قيد المراجعة|مخفي", article_text, re.IGNORECASE):
                    continue
                anchors = article.locator("a[href]")
                for anchor_index in range(min(await anchors.count(), 40)):
                    href = await anchors.nth(anchor_index).get_attribute("href")
                    if not href or not self._looks_like_post_url(href):
                        continue
                    canonical = self._canonicalize_post_url(href)
                    if canonical not in baseline and canonical not in links:
                        links.append(canonical)
            except PlaywrightError:
                continue
        return links

    async def _collect_visible_post_links(self, page: Page) -> set[str]:
        return set(await self._matching_post_links(page, "", set()))

    async def _post_is_visible(self, page: Page, text: str) -> bool:
        expected = self._normalize_text(text)
        articles = page.get_by_role("article")
        for index in range(min(await articles.count(), 20)):
            article = articles.nth(index)
            try:
                if not await article.is_visible():
                    continue
                article_text = self._normalize_text(await article.inner_text())
                if expected and expected not in article_text:
                    continue
                if re.search(r"\b(draft|pending|hidden)\b|مسودة|قيد المراجعة|مخفي", article_text, re.IGNORECASE):
                    continue
                return True
            except PlaywrightError:
                continue
        return False

    async def _wait_post_visible(self, page: Page, text: str, *, timeout: int = 15_000) -> bool:
        deadline = time.monotonic() + timeout / 1_000
        while time.monotonic() < deadline:
            if await self._post_is_visible(page, text):
                return True
            await asyncio.sleep(0.25)
        return False

    async def _resolve_post_evidence(
        self,
        destination_url: str,
        candidate_url: str,
        text: str,
    ) -> PublishEvidence | None:
        if not self._context or not self._browser:
            raise RuntimeError("Facebook publisher has not been started")
        detail = await self._context.new_page()
        try:
            await detail.goto(candidate_url, wait_until="domcontentloaded", timeout=60_000)
            canonical = await detail.evaluate(
                """() => document.querySelector('link[rel="canonical"]')?.href ||
                    document.querySelector('meta[property="og:url"]')?.content || null"""
            )
            permalink = self._canonicalize_post_url(canonical or candidate_url)
            post_id = self._post_id_from_url(canonical or candidate_url)
            if not post_id or not await self._wait_post_visible(detail, text):
                return None
        finally:
            await detail.close()

        publicly_visible = False
        if "/groups/" not in destination_url.lower():
            public_context = await self._browser.new_context(locale="en-US")
            try:
                public_page = await public_context.new_page()
                await public_page.goto(permalink, wait_until="domcontentloaded", timeout=60_000)
                publicly_visible = await self._wait_post_visible(public_page, text)
                public_canonical = await public_page.evaluate(
                    """() => document.querySelector('link[rel="canonical"]')?.href ||
                        document.querySelector('meta[property="og:url"]')?.content || null"""
                )
                if public_canonical:
                    permalink = self._canonicalize_post_url(public_canonical)
                    post_id = self._post_id_from_url(public_canonical) or post_id
            finally:
                await public_context.close()
            if not publicly_visible:
                return None

        return PublishEvidence(
            permalink=permalink,
            post_id=post_id,
            publicly_visible=publicly_visible,
        )

    async def _find_published_post(
        self,
        page: Page,
        destination_url: str,
        text: str,
        baseline: set[str],
        *,
        timeout: int,
    ) -> PublishEvidence | None:
        deadline = time.monotonic() + timeout / 1_000
        rejected: set[str] = set()
        await page.goto(destination_url, wait_until="domcontentloaded", timeout=60_000)
        await self._dismiss_transient_popups(page)
        reload_at = time.monotonic() + 10
        while time.monotonic() < deadline:
            candidates = await self._matching_post_links(page, text, baseline | rejected)
            for candidate in candidates:
                evidence = await self._resolve_post_evidence(destination_url, candidate, text)
                if evidence is not None:
                    return evidence
                rejected.add(candidate)
            if time.monotonic() >= reload_at:
                await page.reload(wait_until="domcontentloaded", timeout=60_000)
                await self._dismiss_transient_popups(page)
                reload_at = time.monotonic() + 10
            await asyncio.sleep(0.5)
        return None

    async def _page_for(self, destination_url: str) -> Page:
        if not self._context:
            raise RuntimeError("Facebook publisher has not been started")
        page = self._pages.get(destination_url)
        if page is None or page.is_closed():
            page = await self._context.new_page()
            self._pages[destination_url] = page
        return page

    async def _publish(
        self,
        destination_url: str,
        text: str,
        media: list[Path],
        *,
        before_publish: BeforePublish | None,
    ) -> PublishEvidence:
        for attempt in range(1, 3):
            try:
                return await self._publish_once(
                    destination_url,
                    text,
                    media,
                    before_publish=before_publish,
                )
            except FacebookPublishUncertainError:
                await self._discard_page(destination_url)
                raise
            except FacebookPublishingStageError as exc:
                # Never replay a click when Facebook may already have accepted
                # it. The outer retry/checkpoint policy receives the uncertainty.
                if attempt == 2 or exc.stage in {"Clicking publish", "Verifying submission"}:
                    await self._discard_page(destination_url)
                    raise
                self.logger.warning(
                    "Recovering Facebook UI before retrying stage=%s destination=%s",
                    exc.stage,
                    destination_url,
                )
                await self._discard_page(destination_url)
        raise AssertionError("unreachable")

    async def _publish_once(
        self,
        destination_url: str,
        text: str,
        media: list[Path],
        *,
        before_publish: BeforePublish | None,
    ) -> PublishEvidence:
        page = await self._page_for(destination_url)
        stage = "Opening destination"
        external_attempt_started = False
        try:
            self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
            await page.goto(destination_url, wait_until="domcontentloaded", timeout=60_000)
            await self._dismiss_transient_popups(page)
            if "login" in page.url or await page.locator('input[name="email"]').count():
                raise FacebookSessionExpiredError("Facebook session is expired; recreate storage_state.json")
            baseline = await self._collect_visible_post_links(page)

            stage = "Opening composer"
            self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
            composer = await self._open_composer(page)

            stage = "Entering text"
            self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
            await composer.click()
            if text:
                await composer.fill(text)

            if media:
                missing = [str(item) for item in media if not item.is_file()]
                if missing:
                    raise FileNotFoundError(f"Downloaded media is missing: {', '.join(missing)}")
                stage = "Uploading media"
                self.logger.info(
                    "Facebook publishing stage=%s destination=%s files=%s",
                    stage,
                    destination_url,
                    len(media),
                )
                await self._set_media_files(page, media)

                stage = "Waiting upload completion"
                self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
                await self._wait_for_upload(page, len(media))

            stage = "Finding publish button"
            self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
            publish = await self._discover_publish_button(page)
            await self._start_publish_monitor(page, publish)

            stage = "Clicking publish"
            self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
            if before_publish is not None:
                before_publish(baseline)
            external_attempt_started = True
            await publish.click()
            await self._confirm_publish_if_requested(page)

            stage = "Verifying submission"
            self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
            result = await self._wait_for_publish(page)
            self.logger.info(
                "Facebook submission confirmed destination=%s evidence=%s",
                destination_url,
                result,
            )

            stage = "Verifying published post"
            self.logger.info("Facebook publishing stage=%s destination=%s", stage, destination_url)
            evidence = await self._find_published_post(
                page,
                destination_url,
                text,
                baseline,
                timeout=90_000,
            )
            if evidence is None:
                raise RuntimeError(
                    "Facebook did not expose a new verified timeline permalink"
                )
            self.logger.info(
                "Facebook post verified destination=%s permalink=%s post_id=%s publicly_visible=%s",
                destination_url,
                evidence.permalink,
                evidence.post_id,
                evidence.publicly_visible,
            )
            return evidence
        except FacebookSessionExpiredError:
            raise
        except PlaywrightError as exc:
            self.logger.exception("Facebook publishing Playwright failure stage=%s destination=%s", stage, destination_url)
            if external_attempt_started:
                raise FacebookPublishUncertainError(
                    f"Facebook publishing became ambiguous during {stage}: {exc}"
                ) from exc
            raise FacebookPublishingStageError(stage, str(exc)) from exc
        except Exception as exc:
            self.logger.error(
                "Facebook publishing failure stage=%s destination=%s reason=%s",
                stage,
                destination_url,
                exc,
            )
            if external_attempt_started:
                raise FacebookPublishUncertainError(
                    f"Facebook publishing became ambiguous during {stage}: {exc}"
                ) from exc
            raise FacebookPublishingStageError(stage, str(exc)) from exc

    async def _wait_for_upload(self, page: Page, expected_files: int) -> None:
        """Wait for rendered previews, enabled actions, no busy UI, and DOM quiet."""
        try:
            handle = await page.wait_for_function(
                """options => {
                    const state = window.__blueSysUploadMonitor;
                    if (!state || !state.root?.isConnected) {
                        return JSON.stringify({error: "composer-lost"});
                    }
                    const visible = element => {
                        const box = element.getBoundingClientRect();
                        const style = getComputedStyle(element);
                        return box.width > 0 && box.height > 0 &&
                            style.display !== "none" && style.visibility !== "hidden";
                    };
                    const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter(visible);
                    if (state.initialDialog && !state.initialDialog.isConnected && !dialogs.length) {
                        return JSON.stringify({error: "composer-lost"});
                    }
                    const scopes = dialogs.length ? dialogs : [document.body];
                    const mediaSelector =
                        'img,video,canvas,[role="img"],[style*="background-image"],' +
                        '[aria-label*="remove" i],[aria-label*="edit photo" i],' +
                        '[aria-label*="edit video" i],[aria-label*="إزالة"],' +
                        '[aria-label*="تعديل الصورة"],[aria-label*="تعديل الفيديو"]';
                    const media = scopes.flatMap(
                        scope => [...scope.querySelectorAll(mediaSelector)].filter(visible)
                    );
                    const fingerprint = element => [
                        element.tagName,
                        element.currentSrc || element.src || "",
                        element.getAttribute("aria-label") || "",
                        element.style?.backgroundImage || "",
                        Math.round(element.getBoundingClientRect().width),
                        Math.round(element.getBoundingClientRect().height),
                    ].join("|");
                    const newMedia = media.filter(
                        element => !state.baseline.has(fingerprint(element))
                    ).length;
                    const busy = scopes.some(scope => [...scope.querySelectorAll(
                        '[role="progressbar"],[aria-busy="true"]'
                    )].some(visible));
                    const action = scopes.some(scope => [...scope.querySelectorAll(
                        'button,[role="button"],input[type="submit"]'
                    )].some(element => {
                        const name = (
                            element.innerText || element.value ||
                            element.getAttribute("aria-label") || ""
                        ).trim();
                        return /^(post|publish|share|next|continue|نشر|مشاركة|التالي|متابعة)$/i.test(name) &&
                            visible(element) && !element.disabled &&
                            element.getAttribute("aria-disabled") !== "true";
                    }));
                    const quietFor = performance.now() - state.lastMutation;
                    if (state.mutations > 0 && newMedia >= options.expected && !busy && action &&
                            quietFor >= options.quietMilliseconds) {
                        return JSON.stringify({
                            newMedia, mutations: state.mutations,
                            quietFor: Math.round(quietFor), expected: options.expected,
                        });
                    }
                    return false;
                }""",
                arg={
                    "expected": expected_files,
                    "quietMilliseconds": max(750, int(self.settings.upload_idle_seconds * 1_000)),
                },
                polling=250,
                timeout=self.settings.upload_timeout_seconds * 1_000,
            )
            evidence = await handle.json_value()
            await handle.dispose()
            if '"error"' in str(evidence):
                raise RuntimeError(f"Facebook composer was lost during upload: {evidence}")
            self.logger.info("Facebook media is ready evidence=%s", evidence)
        finally:
            try:
                await page.evaluate(
                    """() => {
                window.__blueSysUploadMonitor?.observer?.disconnect();
                        delete window.__blueSysUploadMonitor;
                    }"""
                )
            except PlaywrightError:
                pass

    async def _start_publish_monitor(self, page: Page, publish: Locator) -> None:
        await publish.evaluate(
            """button => {
                window.__blueSysPublishMonitor?.observer?.disconnect();
                window.__blueSysPublishMonitor?.parentObserver?.disconnect();
                const root = button.closest('[role="dialog"]') ||
                    button.closest('form') || button.parentElement;
                const state = {
                    root,
                    button,
                    initialUrl: location.href,
                    mutations: 0,
                    lastMutation: performance.now(),
                };
                state.observer = new MutationObserver(() => {
                    state.mutations += 1;
                    state.lastMutation = performance.now();
                });
                state.observer.observe(root, {
                    subtree: true, childList: true, attributes: true, characterData: true,
                });
                state.parentObserver = new MutationObserver(() => {
                    state.mutations += 1;
                    state.lastMutation = performance.now();
                });
                if (root.parentElement) {
                    state.parentObserver.observe(root.parentElement, {childList: true});
                }
                window.__blueSysPublishMonitor = state;
            }"""
        )

    async def _wait_for_publish(self, page: Page) -> str:
        """Require positive DOM evidence that Facebook accepted the submission."""
        try:
            handle = await page.wait_for_function(
                """() => {
                    const state = window.__blueSysPublishMonitor;
                    if (!state) {
                        return /login|checkpoint/i.test(location.href) ? false : "navigation-completed";
                    }
                    const visible = element => {
                        if (!element?.isConnected) return false;
                        const box = element.getBoundingClientRect();
                        const style = getComputedStyle(element);
                        return box.width > 0 && box.height > 0 &&
                            style.display !== "none" && style.visibility !== "hidden";
                    };
                    const alerts = [...document.querySelectorAll(
                        '[role="alert"],[role="status"],[aria-live="assertive"],[aria-live="polite"]'
                    )].filter(visible).map(element => (element.innerText || "").trim());
                    const error = alerts.find(text =>
                        /(couldn.t post|could not post|try again|something went wrong|تعذر النشر|حدث خطأ|حاول مرة أخرى)/i.test(text)
                    );
                    if (error) return `error:${error.slice(0, 200)}`;
                    const success = alerts.find(text =>
                        /(your post|post was published|post shared|published|تم نشر|تمت مشاركة|تمت إضافة منشورك)/i.test(text)
                    );
                    if (success) return "success-notification";
                    const rootClosed = !visible(state.root);
                    const buttonClosed = !visible(state.button);
                    const quietFor = performance.now() - state.lastMutation;
                    if ((rootClosed || buttonClosed) && state.mutations > 0 && quietFor >= 500) {
                        return rootClosed ? "composer-closed" : "publish-control-closed";
                    }
                    return false;
                }""",
                polling=200,
                timeout=30_000,
            )
            result = str(await handle.json_value())
            await handle.dispose()
            if result.startswith("error:"):
                raise RuntimeError(result.removeprefix("error:"))
            return result
        finally:
            try:
                await page.evaluate(
                    """() => {
                        window.__blueSysPublishMonitor?.observer?.disconnect();
                        window.__blueSysPublishMonitor?.parentObserver?.disconnect();
                        delete window.__blueSysPublishMonitor;
                    }"""
                )
            except PlaywrightError:
                pass
