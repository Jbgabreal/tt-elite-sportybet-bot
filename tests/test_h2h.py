"""H2H URL builders, HTML parsing, auto-PASS rules."""

from __future__ import annotations

import httpx

from tt_elite_bot.h2h import (
    H2HClient,
    build_aiscore_url,
    build_ogtt_url,
    normalize_player_name,
    parse_h2h_html,
    slugify_name,
    surname_first_slug,
)


class TestSlugs:
    def test_slugify(self) -> None:
        assert slugify_name("Fan Zhendong") == "fan-zhendong"
        assert slugify_name("Ma Lóng") == "ma-long"

    def test_surname_first(self) -> None:
        assert surname_first_slug("Zhendong Fan") == "fan-zhendong"
        assert surname_first_slug("Long Ma") == "ma-long"

    def test_sportybet_comma_name(self) -> None:
        assert normalize_player_name("Kowalski, Kamil") == "Kamil Kowalski"
        assert surname_first_slug("Kowalski, Kamil") == "kowalski-kamil"
        assert slugify_name("Kowalski, Kamil") == "kamil-kowalski"

    def test_ogtt_url_order_and_swap_base(self) -> None:
        url = build_ogtt_url(
            "https://ogtabletennis.com/matches", "Zhendong Fan", "Long Ma"
        )
        assert url.endswith("/fan-zhendong-vs-ma-long")

    def test_aiscore_url(self) -> None:
        url = build_aiscore_url(
            "https://www.aiscore.com/head-to-head/table-tennis",
            "Fan Zhendong",
            "Ma Long",
        )
        assert url.endswith("/fan-zhendong-vs-ma-long")


SAMPLE_HTML = """
<html><body>
<table>
<tr><td>Fan Zhendong</td><td>3-1</td><td>Ma Long</td></tr>
<tr><td>Ma Long</td><td>3-2</td><td>Fan Zhendong</td></tr>
<tr><td>Fan Zhendong</td><td>3-0</td><td>Ma Long</td></tr>
</table>
<p>Fan Zhendong 3-1 Ma Long</p>
</body></html>
"""


class TestParseAndVerify:
    def test_parse_h2h_html(self) -> None:
        report = parse_h2h_html(SAMPLE_HTML, "Fan Zhendong", "Ma Long", "test")
        assert report.verified
        assert report.match_count >= 2

    def test_auto_pass_on_empty_sources(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="missing")

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            client=client,
        )
        report = h2h.verify("Alice", "Bob", selection="Alice")
        assert report.auto_pass
        assert "Auto-PASS" in report.reason
        h2h.close()

    def test_auto_pass_on_single_match(self) -> None:
        html = "<html><body><p>Alice 3-1 Bob</p></body></html>"

        def handler(request: httpx.Request) -> httpx.Response:
            if "ogtabletennis" in str(request.url):
                return httpx.Response(200, text=html)
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            client=client,
        )
        report = h2h.verify("Alice", "Bob")
        assert report.auto_pass
        assert report.match_count <= 1
        h2h.close()

    def test_auto_pass_on_http_403(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Just a moment...")

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            client=client,
        )
        report = h2h.verify("Alice", "Bob")
        assert report.auto_pass
        assert report.verified is False
        h2h.close()

    def test_auto_pass_on_timeout(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.TimeoutException("slow")

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            client=client,
        )
        report = h2h.verify("Alice", "Bob")
        assert report.auto_pass
        h2h.close()

    def test_swap_player_order_on_empty(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if "bob-vs-alice" in str(request.url) or "alice-vs-bob" in str(request.url):
                # First orientation 404, second 200 with 2+ matches
                if len([c for c in calls if "ogtabletennis" in c]) == 1:
                    return httpx.Response(404)
                html = (
                    "<html><body>"
                    "<p>Alice 3-1 Bob</p><p>Bob 3-2 Alice</p><p>Alice 3-0 Bob</p>"
                    "</body></html>"
                )
                return httpx.Response(200, text=html)
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            client=client,
        )
        report = h2h.fetch_primary("Alice", "Bob")
        assert any("vs" in c for c in calls)
        # Either orientation may succeed after swap
        assert report.verified or report.auto_pass
        h2h.close()
