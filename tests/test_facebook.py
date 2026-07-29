import logging
import time
from types import SimpleNamespace

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from facebook import FacebookPublisher, FacebookPublishUncertainError


def _publisher() -> FacebookPublisher:
    settings = SimpleNamespace(
        facebook_destinations=("https://facebook.example/page",),
        composer_selectors=(),
        open_composer_selectors=(),
        publish_selectors=(),
        upload_timeout_seconds=3,
        upload_idle_seconds=0,
    )
    return FacebookPublisher(settings, logging.getLogger("test.facebook"))


@pytest.mark.asyncio
async def test_discovers_english_immediate_composer_media_and_publish(tmp_path) -> None:
    media = tmp_path / "photo.jpg"
    media.write_bytes(b"image")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div data-pagelet="FeedComposer">
                  <div role="textbox" contenteditable="true" aria-label="What's on your mind?"></div>
                  <button aria-label="Photo/video"
                          onclick="document.querySelector('input[type=file]').click()">Photo/video</button>
                  <input hidden type="file" accept="image/*,video/*" multiple aria-label="Photo/video"
                         onchange="
                           const preview=document.createElement('div');
                           preview.setAttribute('role','img');
                           preview.setAttribute('aria-label','Uploaded photo preview');
                           preview.style='width:200px;height:200px';
                           this.parentElement.appendChild(preview);
                           document.querySelector('button[aria-label=Post]').disabled=false">
                  <button aria-label="Post" disabled>Post</button>
                </div>
                """
            )
            publisher = _publisher()
            composer = await publisher._open_composer(page)
            assert await composer.get_attribute("contenteditable") == "true"
            await publisher._set_media_files(page, [media])
            await publisher._wait_for_upload(page, 1)
            publish = await publisher._discover_publish_button(page)
            assert await publish.get_attribute("aria-label") == "Post"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_publish_verification_requires_composer_close_or_success_status() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <section role="dialog">
                  <div role="textbox" contenteditable="true"></div>
                  <button aria-label="Post" onclick="
                    this.closest('[role=dialog]').remove();
                    const status=document.createElement('div');
                    status.setAttribute('role','status');
                    status.textContent='Your post was published';
                    document.body.appendChild(status)">Post</button>
                </section>
                """
            )
            publisher = _publisher()
            publish = await publisher._discover_publish_button(page)
            await publisher._start_publish_monitor(page, publish)
            await publish.click()
            assert await publisher._wait_for_publish(page) in {
                "success-notification",
                "composer-closed",
            }
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_page_promotion_publishes_original_post_without_reclicking_composer() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <section role="dialog" id="composer">
                  <p>Post settings</p>
                  <p>Post now</p>
                  <button id="publish" aria-label="Post"
                          onclick="this.dataset.clicks = String(+(this.dataset.clicks || 0) + 1)">
                    Post
                  </button>
                </section>
                """
            )
            publisher = _publisher()
            publish = page.locator("#publish")
            await publisher._start_publish_monitor(page, publish)
            await page.evaluate(
                """() => {
                    const dialog = document.createElement("section");
                    dialog.setAttribute("role", "dialog");
                    dialog.innerHTML = `
                        <p>هل تريد استضافة مناسبة؟</p>
                        <button id="original" aria-label="نشر المنشور الأصلي"
                                onclick="this.dataset.clicked='true'">
                            نشر المنشور الأصلي
                        </button>`;
                    document.body.appendChild(dialog);
                }"""
            )

            await publisher._confirm_publish_if_requested(page)

            assert await publish.get_attribute("data-clicks") is None
            assert await page.locator("#original").get_attribute("data-clicked") == "true"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_dismisses_known_popup_without_closing_composer() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <section role="dialog" id="popup">
                  <p>Turn on notifications?</p>
                  <button onclick="this.closest('section').remove()">Not now</button>
                </section>
                <section role="dialog" id="composer">
                  <p>Create post</p>
                  <div role="textbox" contenteditable="true"></div>
                </section>
                """
            )
            await _publisher()._dismiss_transient_popups(page)
            assert await page.locator("#popup").count() == 0
            assert await page.locator("#composer").count() == 1
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_discovers_arabic_overlay_composer_and_publish() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <button role="button" aria-label="إنشاء منشور"
                        onclick="document.querySelector('[role=dialog]').hidden = false">
                  إنشاء منشور
                </button>
                <section role="dialog" hidden>
                  <div contenteditable="true" data-placeholder="بم تفكر؟"></div>
                  <div role="button" aria-label="نشر">نشر</div>
                </section>
                """
            )
            publisher = _publisher()
            composer = await publisher._open_composer(page)
            assert await composer.get_attribute("data-placeholder") == "بم تفكر؟"
            publish = await publisher._discover_publish_button(page)
            assert await publish.get_attribute("aria-label") == "نشر"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_advances_new_arabic_multistep_composer() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <section role="dialog">
                  <div contenteditable="true" role="textbox" aria-placeholder="بم تفكر؟"></div>
                  <div role="button" aria-label="التالي"
                       onclick="this.hidden=true; document.querySelector('#publish').hidden=false">
                    التالي
                  </div>
                  <div id="publish" role="button" aria-label="نشر" hidden>نشر</div>
                </section>
                """
            )
            publisher = _publisher()
            publish = await publisher._discover_publish_button(page)
            assert await publish.get_attribute("aria-label") == "نشر"
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_discovers_arabic_group_inline_opener() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <div data-pagelet="GroupInlineComposer">
                  <div role="button" onclick="document.querySelector('section').hidden=false">
                    اكتب شيئًا...
                  </div>
                </div>
                <section role="dialog" hidden>
                  <div contenteditable="true" role="textbox" aria-placeholder="اكتب شيئًا..."></div>
                  <div role="button" aria-label="نشر">نشر</div>
                </section>
                """
            )
            publisher = _publisher()
            composer = await publisher._open_composer(page)
            assert await composer.get_attribute("aria-placeholder") == "اكتب شيئًا..."
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_album_upload_waits_for_every_expected_preview(tmp_path) -> None:
    first = tmp_path / "one.jpg"
    second = tmp_path / "two.jpg"
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <section role="dialog">
                  <input type="file" multiple aria-label="Photo/video" onchange="
                    const addPreview = label => {
                      const preview=document.createElement('div');
                      preview.setAttribute('role','img');
                      preview.setAttribute('aria-label',label);
                      preview.style='width:100px;height:100px';
                      this.parentElement.appendChild(preview);
                    };
                    addPreview('preview one');
                    setTimeout(() => addPreview('preview two'), 300);
                  ">
                  <button aria-label="Post">Post</button>
                </section>
                """
            )
            publisher = _publisher()
            await publisher._start_upload_monitor(page)
            await page.locator('input[type="file"]').set_input_files([str(first), str(second)])
            started = time.monotonic()

            await publisher._wait_for_upload(page, 2)

            assert time.monotonic() - started >= 0.25
            assert await page.locator('[role="img"]').count() == 2
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_uncertain_publish_is_never_replayed_inside_publisher() -> None:
    publisher = _publisher()
    calls = 0

    async def uncertain(destination, text, media, *, before_publish):
        nonlocal calls
        calls += 1
        raise FacebookPublishUncertainError("post-click timeout")

    publisher._publish_once = uncertain

    with pytest.raises(FacebookPublishUncertainError):
        await publisher._publish(
            "https://facebook.example/page",
            "text",
            [],
            before_publish=None,
        )
    assert calls == 1


@pytest.mark.asyncio
async def test_disconnected_browser_is_restarted_before_publish() -> None:
    publisher = _publisher()
    destination = publisher.settings.facebook_destinations[0]
    events: list[str] = []
    publisher._context = object()
    publisher._browser = SimpleNamespace(is_connected=lambda: False)

    async def close() -> None:
        events.append("close")

    async def start() -> None:
        events.append("start")
        publisher._context = object()
        publisher._browser = SimpleNamespace(is_connected=lambda: True)

    async def publish(destination_url, text, media, *, before_publish):
        events.append("publish")
        assert destination_url == destination
        return SimpleNamespace(permalink=f"{destination}/posts/1", post_id="1")

    publisher.close = close
    publisher.start = start
    publisher._publish = publish

    evidence = await publisher.publish_destination(destination, "text", [])

    assert events == ["close", "start", "publish"]
    assert evidence.post_id == "1"


@pytest.mark.asyncio
async def test_playwright_failure_after_side_effect_boundary_is_uncertain() -> None:
    class FailingPage:
        url = "https://facebook.example/page"

        async def goto(self, *args, **kwargs):
            return None

        def locator(self, selector):
            return SimpleNamespace(count=lambda: _value(0))

    async def _value(value):
        return value

    publisher = _publisher()
    publisher._page_for = lambda destination: _value(FailingPage())
    publisher._dismiss_transient_popups = lambda page: _value(None)
    publisher._collect_visible_post_links = lambda page: _value(set())
    publisher._open_composer = lambda page: _value(SimpleNamespace(
        click=lambda: _value(None),
        fill=lambda text: _value(None),
    ))
    publisher._discover_publish_button = lambda page: _value(SimpleNamespace(
        click=lambda: _raise_timeout(),
    ))
    publisher._start_publish_monitor = lambda page, publish: _value(None)

    async def _raise_timeout():
        raise PlaywrightTimeoutError("click became ambiguous")

    with pytest.raises(FacebookPublishUncertainError):
        await publisher._publish_once(
            "https://facebook.example/page",
            "text",
            [],
            before_publish=lambda baseline: None,
        )


@pytest.mark.asyncio
async def test_timeline_match_requires_new_permalink_and_extracts_post_id() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(
                """
                <article role="article">
                  <p>production marker</p>
                  <a href="https://www.facebook.com/BlueSysCo/posts/122116973145387823/?tracking=1">
                    just now
                  </a>
                </article>
                """
            )
            publisher = _publisher()
            links = await publisher._matching_post_links(
                page,
                "production marker",
                {"https://www.facebook.com/BlueSysCo/posts/older"},
            )

            assert links == [
                "https://www.facebook.com/BlueSysCo/posts/122116973145387823/"
            ]
            assert publisher._post_id_from_url(links[0]) == "122116973145387823"
            assert await publisher._matching_post_links(
                page,
                "production marker",
                set(links),
            ) == []
        finally:
            await browser.close()
