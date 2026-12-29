"""Owner-visible import and refresh behavior, with no network or account dependency."""

import asyncio
from email.message import EmailMessage
from unittest.mock import AsyncMock

import httpx
import pytest

from dqx.app.sources import Link, SourceError, canonical_url, document, fetch


def test_a_pasted_title_stays_whole_and_long_text_is_marked_incomplete() -> None:
    raw = "名称,总价\r\n城南,690\r\n"
    assert document("大床房 860 元/晚，\n含早", "x").title == "大床房 860 元/晚， 含早"
    imported = document("prices.csv", raw.encode("utf-8-sig"))
    assert imported.digest == document("prices.csv", raw.replace("\r\n", "\n")).digest
    assert imported.digest != document("prices.csv", raw.replace("690", "640")).digest
    assert document("catalog.md", "茶" * 16001).truncated
    for invalid in [b"\xff", b" ", b"text\0data", b"x" * (1024 * 1024 + 1)]:
        with pytest.raises(SourceError):
            document("file.txt", invalid)


def test_day_off_does_not_extend_through_the_exclusive_end_date() -> None:
    calendar = """BEGIN:VCALENDAR
X-WR-CALNAME:假日
BEGIN:VEVENT
DTSTAMP:20260924T105433Z
DTSTART;VALUE=DATE:20270101
DTEND;VALUE=DATE:20270102
SUMMARY:元旦
DESCRIPTION:公众假期\\n显示设置
END:VEVENT
BEGIN:VEVENT
DTSTART;VALUE=DATE:20270124
DTEND;VALUE=DATE:20270126
SUMMARY:调休
END:VEVENT
END:VCALENDAR"""
    view = document("dates.ics", calendar)
    assert view.kind == "calendar" and view.title == "假日"
    assert "2027-01-01 周五" in view.text and "公众假期" in view.text
    assert "2027-01-02" not in view.text
    assert "2027-01-25" in view.text and "2027-01-26" not in view.text
    assert (
        view.digest
        == document("dates.ics", calendar.replace("105433", "110200")).digest
    )


def test_calendar_preserves_exceptions_and_omits_attendees_alarms() -> None:
    calendar = """BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART;TZID=Asia/Tokyo:20261230T210000
DTEND;TZID=Asia/Tokyo:20261230T213000
SUMMARY:酒店
 入住
RRULE:FREQ=WEEKLY;COUNT=2
EXDATE;TZID=Asia/Singapore:20270106T200000
ATTENDEE:private-contact
BEGIN:VALARM
DESCRIPTION:secret-alarm
END:VALARM
END:VEVENT
END:VCALENDAR"""
    view = document("hotel.ics", calendar)
    assert "酒店入住" in view.text and "21:00:00 Asia/Tokyo" in view.text
    assert "未展开" in view.text and "20270106T200000 Asia/Singapore" in view.text
    assert "private-contact" not in view.text and "secret-alarm" not in view.text
    for bad in ("20260231", "20261301"):
        with pytest.raises(SourceError):
            document("hotel.ics", calendar.replace("20261230", bad))
    with pytest.raises(SourceError):
        document("hotel.ics", calendar.replace("END:VEVENT", ""))


def test_mail_reads_the_plain_part_without_addresses_or_attachments() -> None:
    mail = EmailMessage()
    mail["Subject"] = "酒店回复 · 更正"
    mail["From"] = "sender"
    mail["Received"] = "by private-server; Fri, 25 Dec 2026 15:33:00 +0900"
    mail["Date"] = "Fri, 25 Dec 2026 15:32:51 +0900"
    mail.set_content("行李可以寄存，鲜花还在确认。", cte="base64")
    mail.add_alternative("<p>与正文重复的 HTML</p>", subtype="html")
    mail.add_attachment("私人附件", filename="hidden.txt")
    mail.add_attachment("署名", disposition="inline", filename="signature.txt")
    view = document("hotel.eml", mail.as_bytes())
    assert view.kind == "mail" and view.title == "酒店回复 · 更正"
    assert "15:32:51+09:00" in view.text and "15:33:00+09:00" in view.text
    assert "鲜花还在确认" in view.text
    assert not any(
        value in view.text
        for value in ("署名", "HTML", "私人附件", "private-server", "sender")
    )


def test_web_only_message_and_attachment_only_message() -> None:
    mail = EmailMessage()
    mail["Subject"] = "换场地"
    mail.set_content(
        "<p>改在二楼</p><img src='https://tracker.test/pixel'>", subtype="html"
    )
    view = document("notice.eml", mail.as_bytes())
    assert "改在二楼" in view.text and "tracker" not in view.text
    assert view.links == ()
    mail.add_header("Content-Disposition", "attachment", filename="file.html")
    with pytest.raises(SourceError, match="附件"):
        document("notice.eml", mail.as_bytes())


@pytest.fixture
async def dns(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    resolver = AsyncMock(return_value=[(0, 0, 0, "", ("2000::1", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    return resolver


@pytest.fixture
async def send(monkeypatch: pytest.MonkeyPatch, dns: AsyncMock) -> AsyncMock:
    transport = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "send", transport)
    return transport


def test_rejects_private_or_credentialed_links_before_they_are_saved() -> None:
    for url in (
        "file:///private",
        "http://example.test",
        "https://localhost/test",
        "https://[::1]/test",
        "https://example.test:8080/",
        "https://someone:@example.test/",
        "https://example.test/?access_token=private",
        "https://example.test/?calendarToken=private",
        "https://example.test/?X-Amz-Signature=private",
        "https://calendar.google.com/calendar/ical/demo/private-sample/basic.ics",
        "https://calendar.test/secret/demo.ics",
    ):
        with pytest.raises(SourceError) as caught:
            canonical_url(url)
        assert "private" not in str(caught.value)


async def test_redirect_rechecks_destination_and_does_not_reuse_cookies(
    dns: AsyncMock, send: AsyncMock
) -> None:
    redirect = httpx.Response(
        302, headers={"location": "/today", "set-cookie": "unused=yes"}
    )
    send.side_effect = [redirect, httpx.Response(200, text="演出推迟至下周")]
    view = await fetch("https://news.test/start")
    assert view.url == "https://news.test/today" and "下周" in view.text
    assert dns.await_count == 2
    request = send.await_args_list[-1].args[0]
    assert request.url.host == "2000::1"
    assert request.headers["Host"] == request.extensions["sni_hostname"] == "news.test"
    assert "authorization" not in request.headers and "cookie" not in request.headers
    send.reset_mock()
    dns.side_effect = [dns.return_value, [(0, 0, 0, "", ("::1", 443))]]
    send.side_effect = [redirect]
    with pytest.raises(SourceError, match="公开"):
        await fetch("https://news.test/start")
    assert send.await_count == 1


async def test_refuses_cross_site_redirects_partial_pages_and_false_empty_successes(
    send: AsyncMock,
) -> None:
    send.side_effect = [
        httpx.Response(302, headers={"location": "https://different.test/"}),
        httpx.Response(206, text="第一部分"),
        httpx.Response(429, text="限流"),
        httpx.Response(200, text="x" * (4 * 1024 * 1024 + 1)),
        httpx.Response(200, content=b"binary"),
        httpx.Response(200, html="<title>App</title><script>load()</script>"),
        httpx.ReadTimeout("timeout"),
    ]
    for reason in ["其他网站", "206", "限制", "MiB", "可读", "正文", "超时"]:
        with pytest.raises(SourceError, match=reason):
            await fetch("https://news.test/")


async def test_changes_to_scripts_do_not_wake_the_agent_but_a_new_price_does(
    send: AsyncMock,
) -> None:
    html = """<title>展览</title><nav>首页</nav><script>updatedAt=1</script>
<header>登录</header><div role="main"><div><p hidden>旧票价 50 元</p></div>
<div style="display: none"><div>嵌套</div>敬请期待</div><p>票价 36 元</p></div>"""
    send.side_effect = [
        httpx.Response(200, html=variant)
        for variant in (html, html.replace("At=1", "At=2"), html.replace("36", "30"))
    ]
    initial, noise, cheaper = [await fetch("https://tickets.test/") for _ in range(3)]
    assert initial.title == "展览" and initial.text == "票价 36 元"
    assert initial.digest == noise.digest != cheaper.digest


async def test_illustration_and_permalink_come_from_the_page_without_loading_either(
    dns: AsyncMock, send: AsyncMock
) -> None:
    html = """<title>今日藏品</title><meta property="og:image" content="/old-cover.jpg">
    <header><a href="/welcome">欢迎</a><img src="/cover.jpg" alt="封面"></header>
    <main><h1>每日欣赏</h1><figure><a href="../works/summer-day/">
    <img src="/small.jpg" width="620" height="400" alt="Grass in sunshine."
    srcset="/small.jpg 620w, //images.museum.test/day.png?w=2048&amp;fit=clip 2048w">
    </a></figure><h2>Summer Day</h2><p>作品创作于 1920 年。</p>
    <a href="../works/summer-day/">再看一次</a><a href="credits"><b>画家</b>介绍</a>
    <a href="page/2" rel="next">下一页</a></main>"""
    send.return_value = httpx.Response(200, html=html)
    view = await fetch("https://museum.test/highlights/today")
    assert view.links == (
        Link(
            "Summer Day", "https://images.museum.test/day.png?w=2048&fit=clip", "image"
        ),
        Link("Summer Day", "https://museum.test/works/summer-day/", "page"),
        Link("画家介绍", "https://museum.test/highlights/credits", "page"),
    )
    assert "作品创作于" in view.text and "https://" not in view.text
    assert send.await_count == dns.await_count == 1


async def test_an_image_wrapped_in_a_full_size_photo_link_does_not_offer_the_thumbnail(
    send: AsyncMock,
) -> None:
    send.return_value = httpx.Response(
        200,
        html="""
    <main><figure><a href="/full.JPG"><img src="/thumb.jpg" alt="封面预览"></a>
    <figcaption>落日和礁石</figcaption></figure></main>""",
    )
    view = await fetch("https://museum.test/painting")
    assert view.links == (Link("落日和礁石", "https://museum.test/full.JPG", "image"),)


async def test_hidden_images_trackers_private_targets_and_navigation_are_not_openable(
    send: AsyncMock,
) -> None:
    html = """<main><p>活动已改期</p>
    <script>document.write('<a href="/script">外部脚本</a>')</script>
    <nav><a href="/topics">分类</a></nav>
    <div hidden><a href="/hidden">不可见</a></div>
    <img width="1" src="https://images.test/one.gif" alt="小图">
    <img src="/tracking-pixel.png" alt="示意图">
    <img src="/badge.png" style="display:none" alt="隐藏">
    <img src="data:image/png;base64,ignored" alt="内嵌">
    <a href="http://plain.test/a">非加密</a><a href="javascript:alert()">运行</a>
    <a href="file:///etc/test">文件</a><a href="https://local.test:444/path">端口</a>
    <a href="https://visitor:@site.test/">登录</a>
    <a href="//localhost/x">机器</a><a href="//[::1]/x">本地</a>
    <a href="/article?access_token=private">私密地址</a>
    <a href="/redirect?url=https://local.test/">跳转</a>
    <a href="#section">回到顶部</a><a href="/show">同一个页面</a>
    <a href="/tickets?utm_source=campaign">公开票务</a></main>"""
    send.return_value = httpx.Response(200, html=html)
    view = await fetch("https://museum.test/show")
    assert view.links == (Link("公开票务", "https://museum.test/tickets", "page"),)
    assert "private" not in repr(view)
    assert send.await_count == 1


async def test_only_retained_destinations_affect_a_page_watch(send: AsyncMock) -> None:
    html = """<main><p>作品</p><img src="/scene.png" alt="当天风景">
    <nav><a href="/gallery">分类</a></nav></main>"""
    send.side_effect = [
        httpx.Response(200, html=v)
        for v in (
            html,
            html.replace("/gallery", "/new"),
            html.replace("/scene", "/other"),
        )
    ]
    first, noise, changed = [await fetch("https://museum.test/") for _ in range(3)]
    assert first.text == noise.text == changed.text
    assert first.digest == noise.digest != changed.digest


async def test_page_links_are_bounded_and_image_metadata_is_a_fallback_only(
    send: AsyncMock,
) -> None:
    links = "".join(f'<a href="/docs/{i}">文章 {i}</a>' for i in range(30))
    send.return_value = httpx.Response(
        200,
        html=f"""
    <meta property="og:image" content="/cover.jpg">
    <meta property="og:image:alt" content="远山"><main>{links}</main>""",
    )
    page = await fetch("https://museum.test/gallery")
    assert len(page.links) == 8
    assert page.links[0] == Link("远山", "https://museum.test/cover.jpg", "image")
    assert len({x.url for x in page.links}) == 8


async def test_rss_reads_stories_not_feed_generation_time_or_embedded_resources(
    send: AsyncMock,
) -> None:
    xml = """<rss><channel><title>花市</title><lastBuildDate>Monday</lastBuildDate>
<item><title>开放</title><link>/notice</link><description><![CDATA[<p>周日 10:00</p>
<script>private</script>]]></description></item></channel></rss>"""
    send.side_effect = [
        httpx.Response(200, text=body, headers={"Content-Type": "application/rss+xml"})
        for body in (
            xml,
            xml.replace("Monday", "Tuesday"),
            "<rss/>",
            "<!DOCTYPE rss>" + xml,
        )
    ]
    first, second = [await fetch("https://market.test/feed") for _ in range(2)]
    assert first.digest == second.digest
    assert (
        first.title == "花市"
        and "周日 10:00" in first.text
        and "private" not in first.text
    )
    assert "https://market.test/notice" in first.text
    for _ in range(2):
        with pytest.raises(SourceError):
            await fetch("https://market.test/feed")


async def test_github_uses_the_observed_revision_even_if_default_branch_moves(
    send: AsyncMock,
) -> None:
    sha = "c" * 40
    atom = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>开源新工具</title>
<link href="https://github.com/team/demo/commit/{sha}" /></entry></feed>"""
    send.side_effect = [
        httpx.Response(
            200, text=atom, headers={"Content-Type": "application/atom+xml"}
        ),
        httpx.Response(
            200, html="<nav>按钮</nav><article><h1>Demo</h1><p>使用说明</p></article>"
        ),
        httpx.Response(200, text=atom.replace("team/demo", "team/other")),
    ]
    repo = await fetch("team/demo")
    assert repo.url == "https://github.com/team/demo"
    assert send.await_args_list[-1].args[0].url.path == f"/team/demo/tree/{sha}"
    assert (
        "开源新工具" in repo.text
        and "使用说明" in repo.text
        and "按钮" not in repo.text
    )
    with pytest.raises(SourceError):
        await fetch(repo.url)


async def test_a_repository_that_moved_is_read_at_its_new_address(
    send: AsyncMock,
) -> None:
    sha = "d" * 40
    atom = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>修好登录</title>
<link href="https://github.com/new-team/demo/commit/{sha}" /></entry></feed>"""
    send.side_effect = [
        httpx.Response(
            301, headers={"Location": "https://github.com/new-team/demo/commits.atom"}
        ),
        httpx.Response(
            200, text=atom, headers={"Content-Type": "application/atom+xml"}
        ),
        httpx.Response(200, html="<article><h1>Demo</h1></article>"),
    ]
    repo = await fetch("https://github.com/team/demo")
    assert repo.url == "https://github.com/new-team/demo" and "修好登录" in repo.text


async def test_pr_has_its_own_head_commit_and_reports_limit_without_retrying_forever(
    send: AsyncMock,
) -> None:
    url = "https://github.com/demo/tool/pull/8"
    pr = {
        "html_url": url,
        "title": "批量导出",
        "state": "open",
        "updated_at": "2026-12-08T00:00:00Z",
        "number": 8,
        "comments": 4,
        "head": {"sha": "a" * 40},
        "base": {"ref": "main"},
    }
    send.side_effect = [
        httpx.Response(200, json=pr),
        httpx.Response(200, json=pr | {"head": {"sha": "b" * 40}}),
        httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}),
    ]
    old = await fetch(url)
    new = await fetch(url)
    assert old.digest != new.digest
    assert "b" * 40 in new.text and "main" in new.text
    with pytest.raises(SourceError, match="限制"):
        await fetch(url)
    assert send.await_count == 3


async def test_observations_join_by_station_not_position_and_distinguish_zero_from_missing(
    send: AsyncMock,
) -> None:
    url = "https://api-open.data.gov.sg/v2/real-time/api/rainfall"
    records = [{"stationId": "s2", "value": 0}, {"stationId": "s1", "value": 1.5}]
    stations = [
        {"id": "s1", "name": "West"},
        {"id": "s2", "name": "East"},
        {"id": "s3", "name": "North"},
    ]
    responses = []
    for rows in (
        records,
        [*records[::-1], {"stationId": "s3", "value": None}],
        [],
        [records[0], records[0]],
    ):
        data = {
            "stations": stations,
            "readingUnit": "mm",
            "readings": [{"timestamp": "2026-12-16T13:05:00+08:00", "data": rows}],
        }
        responses.append(httpx.Response(200, json={"errorMsg": "", "data": data}))
    send.side_effect = responses
    first = await fetch(url)
    assert first.digest == (await fetch(url)).digest
    assert "13:05:00+08:00" in first.text and "5 分钟" in first.text
    assert "East (s2) · 0 mm" in first.text and "West (s1) · 1.5 mm" in first.text
    assert "North (s3) · 本次缺测" in first.text
    assert "https://data.gov.sg/open-data-licence" in first.text
    for _ in range(2):
        with pytest.raises(SourceError):
            await fetch(url)


async def test_forecast_preserves_validity_window_even_when_words_stay_the_same(
    send: AsyncMock,
) -> None:
    url = "https://api-open.data.gov.sg/v2/real-time/api/two-hr-forecast"
    responses = []
    for hour in (13, 14):
        item = {
            "forecasts": [{"area": "Sentosa", "forecast": "Cloudy"}],
            "valid_period": {
                "start": f"2026-12-16T{hour}:00:00+08:00",
                "end": f"2026-12-16T{hour + 2}:00:00+08:00",
            },
            "update_timestamp": f"2026-12-16T{hour}:03:21+08:00",
        }
        responses.append(
            httpx.Response(200, json={"errorMsg": None, "data": {"items": [item]}})
        )
    send.side_effect = responses
    earlier = await fetch(url)
    later = await fetch(url)
    assert earlier.digest != later.digest
    assert "Sentosa · Cloudy" in earlier.text and "Sentosa · Cloudy" in later.text
    assert "16:00:00+08:00" in later.text and "14:03:21+08:00" in later.text


async def test_retries_a_connection_once_and_reads_the_declared_legacy_charset(
    send: AsyncMock,
) -> None:
    page = '<meta charset="gb2312"><p>周六起暂停营业</p>'
    send.side_effect = [
        httpx.ConnectTimeout("slow"),
        httpx.Response(
            200, content=page.encode("gbk"), headers={"content-type": "text/html"}
        ),
    ]
    assert (await fetch("https://events.test/")).text == "周六起暂停营业"
    send.side_effect = [httpx.ConnectTimeout("slow"), httpx.ConnectTimeout("slow")]
    with pytest.raises(SourceError, match="超时"):
        await fetch("https://events.test/")


async def test_release_feed_distinguishes_the_link_watched_from_the_tag_found(
    send: AsyncMock,
) -> None:
    url = "https://github.com/demo/tool/releases"
    atom = f"""<feed xmlns="http://www.w3.org/2005/Atom"><title>Releases</title>
<entry><title>v2 beta</title><link href="{url}/tag/v2-beta" />
<content type="html">&lt;span&gt;新增导入功能&lt;/span&gt;</content></entry></feed>"""
    latest = {
        "tag_name": "v1",
        "html_url": url + "/tag/v1",
        "name": None,
        "prerelease": False,
        "published_at": "2026-12-03T00:00:00Z",
        "body": "稳定版本",
    }
    send.side_effect = [
        httpx.Response(
            200, text=atom, headers={"content-type": "application/atom+xml"}
        ),
        httpx.Response(200, json=latest),
        httpx.Response(200, json=latest),
    ]
    feed = await fetch(url)
    assert feed.url == url and "v2-beta" in feed.text and "新增导入功能" in feed.text
    stable = await fetch(f"{url}/latest")
    assert stable.url == f"{url}/latest" and "稳定版本" in stable.text
    with pytest.raises(SourceError):
        await fetch(f"{url}/tag/v2-beta")


async def test_a_linked_photo_does_not_recommend_older_photos_mentioned_inline(
    send: AsyncMock,
) -> None:
    html = """<main><article><a href="/works/391"><img src="/cover.jpg" alt="晨雾中的河面"></a>
    <h2>延伸阅读</h2>
    <p>对照去年的 <a href="/works/221">同一条河</a>，可以发现变化。</p>
    <p><a href="/visit">展览开放时间</a></p></article>
    <a href="/gallery/page/2">往期作品</a>
    <div class="notification-bar"><a href="/sale">限时优惠</a></div>
    <a href="/all">More</a></main>"""
    send.return_value = httpx.Response(200, html=html)
    view = await fetch("https://gallery.test/")
    assert view.links == (
        Link("晨雾中的河面", "https://gallery.test/cover.jpg", "image"),
        Link("晨雾中的河面", "https://gallery.test/works/391", "page"),
        Link("展览开放时间", "https://gallery.test/visit", "page"),
    )


async def test_relative_images_follow_the_declared_base_but_never_an_unsafe_one(
    send: AsyncMock,
) -> None:
    html = """<base href="/works/"><main><a href="exhibit"><img alt="" src="night.png">
    展览预告</a><a href="https://tickets.test/show">公开票价</a></main>"""
    send.side_effect = [
        httpx.Response(200, html=html),
        httpx.Response(200, html=html.replace("/works/", "https://localhost/")),
    ]
    view = await fetch("https://gallery.test/news/today")
    assert view.links[:2] == (
        Link("展览预告", "https://gallery.test/works/night.png", "image"),
        Link("展览预告", "https://gallery.test/works/exhibit", "page"),
    )
    blocked = await fetch("https://gallery.test/news/today")
    assert blocked.links == (Link("公开票价", "https://tickets.test/show", "page"),)
    assert send.await_count == 2


async def test_previews_and_srcset_are_subject_to_the_same_link_filters(
    send: AsyncMock,
) -> None:
    html = """<meta property="og:image" content="/one.gif">
    <meta property="og:image:width" content="1"><meta property="og:image:alt" content="预览">
    <main><p>本期活动</p>
    <img alt="照片" src="/photo.jpg?w=1" srcset="/image.jpg?signature=private 2048w">
    <img alt="装饰" class="site-logo" src="/mark.jpg">
    <img alt="装饰" style="opacity:0" src="/transparent.jpg">
    <a href="/photo.jpg?token=private"><img src="/invalid.svg" alt="照片"></a>
    <a href="https://images.test/annual.png" aria-label="原图">打开图片</a>
    </main>"""
    send.return_value = httpx.Response(200, html=html)
    view = await fetch("https://gallery.test/")
    assert view.links == (Link("打开图片", "https://images.test/annual.png", "image"),)
    assert "private" not in repr(view)
    assert send.await_count == 1
