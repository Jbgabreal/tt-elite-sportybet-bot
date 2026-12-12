"""H2H URL builders, name normalization, ogtt board parsing, auto-PASS rules."""

from __future__ import annotations

import httpx

from tt_elite_bot.h2h import (
    H2HClient,
    build_aiscore_url,
    build_ogtt_url,
    build_scores24_url,
    card_to_report,
    find_ogtt_card,
    fold_ascii,
    names_match,
    normalize_player_name,
    parse_h2h_html,
    parse_ogtt_matches_listing,
    report_from_win_counts,
    selection_in_name,
    slugify_name,
    surname_first_slug,
    surname_token,
)


class TestSlugsAndNames:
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

    def test_polish_diacritic_folding(self) -> None:
        assert fold_ascii("Paweł Łuczak") == "pawel luczak"
        assert fold_ascii("Świątek") == "swiatek"
        assert "l" in fold_ascii("Łódź")
        assert slugify_name("Paweł, Łukasz") == "lukasz-pawel"
        assert surname_first_slug("Łuczak, Paweł") == "luczak-pawel"

    def test_names_match_order_insensitive(self) -> None:
        assert names_match("Misiak, Mateusz", "Mateusz Misiak")
        assert names_match("Sulkowski, Karol", "Karol Sulkowski")
        assert selection_in_name("Mucha, Grzegorz", "Grzegorz Mucha")
        assert surname_token("Misiak, Mateusz") == "misiak"

    def test_ogtt_url_order_and_swap_base(self) -> None:
        url = build_ogtt_url(
            "https://ogtabletennis.com/matches", "Zhendong Fan", "Long Ma"
        )
        assert url.endswith("/fan-zhendong-vs-ma-long")
        # SportyBet Last, First → surname-first slug
        url2 = build_ogtt_url(
            "https://ogtabletennis.com/matches",
            "Sulkowski, Karol",
            "Mugowski, Arkadiusz",
        )
        assert "sulkowski-karol" in url2
        assert "mugowski-arkadiusz" in url2

    def test_aiscore_url(self) -> None:
        url = build_aiscore_url(
            "https://www.aiscore.com/head-to-head/table-tennis",
            "Fan Zhendong",
            "Ma Long",
        )
        assert url.endswith("/fan-zhendong-vs-ma-long")

    def test_scores24_url(self) -> None:
        url = build_scores24_url(
            "https://scores24.live/en/table-tennis/h2h",
            "Sulkowski, Karol",
            "Mugowski, Arkadiusz",
        )
        assert "karol-sulkowski" in url
        assert "arkadiusz-mugowski" in url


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

OGTT_BOARD_SNIPPET = """
TT Elite Series
08:40 PM
Sulkowski
Karol
wins
24/49
sweeps
6/49
Mugowski
Arkadiusz
wins
25/49
sweeps
9/49
STATS:
NEUTRAL
49
H2H
https://ogtabletennis.com/matches/mugowski-arkadiusz-vs-sulkowski-karol
TT Elite Series
08:55 PM
Fira
Damian
wins
7/14
sweeps
1/14
Sikon
Mateusz
wins
7/14
sweeps
1/14
https://ogtabletennis.com/matches/fira-damian-vs-sikon-mateusz
Pyrek
Dawid
wins
1/10
sweeps
0/10
Mucha
Grzegorz
wins
9/10
sweeps
5/10
https://ogtabletennis.com/matches/mucha-grzegorz-vs-pyrek-dawid
Misiak
Mateusz
wins
37/58
sweeps
17/58
Maruszak
Piotr
wins
21/58
sweeps
6/58
https://ogtabletennis.com/matches/maruszak-piotr-vs-misiak-mateusz
"""


class TestOgttBoardParsing:
    def test_parse_live_style_cards(self) -> None:
        cards = parse_ogtt_matches_listing(OGTT_BOARD_SNIPPET)
        assert len(cards) >= 4
        card = find_ogtt_card(
            cards, "Sulkowski, Karol", "Mugowski, Arkadiusz"
        )
        assert card is not None
        assert {card.wins_a, card.wins_b} == {24, 25}
        assert card.meetings == 49

    def test_card_to_report_preserves_sportybet_names(self) -> None:
        cards = parse_ogtt_matches_listing(OGTT_BOARD_SNIPPET)
        card = find_ogtt_card(cards, "Pyrek, Dawid", "Mucha, Grzegorz")
        assert card is not None
        report = card_to_report(card, "Pyrek, Dawid", "Mucha, Grzegorz")
        assert report.verified
        assert report.match_count == 10
        assert selection_in_name("Mucha, Grzegorz", report.matches[0].winner) or any(
            selection_in_name("Mucha, Grzegorz", m.winner) for m in report.matches
        )
        mucha_wins = sum(
            1 for m in report.matches if selection_in_name("Mucha, Grzegorz", m.winner)
        )
        assert mucha_wins == 9
        assert "ogtabletennis:" in report.reason
        assert "9-1" in report.reason or "1-9" in report.reason

    def test_report_from_win_counts_fail_closed_thin(self) -> None:
        report = report_from_win_counts(
            "A", "B", wins_a=1, wins_b=0, source="ogtabletennis"
        )
        assert report.auto_pass
        assert not report.verified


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
        assert "Auto-PASS" in report.reason or "unverifiable" in report.reason.lower()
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
        # Diagnostic should mention sources
        assert "unverifiable" in report.reason.lower() or "Auto-PASS" in report.reason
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
        assert report.verified or report.auto_pass
        h2h.close()

    def test_rendered_board_preferred_and_cached(self) -> None:
        fetches: list[str] = []

        def rendered(url: str) -> str:
            fetches.append(url)
            return OGTT_BOARD_SNIPPET

        def handler(request: httpx.Request) -> httpx.Response:
            # Force httpx path to fail so board must win.
            return httpx.Response(403, text="Just a moment...")

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            tertiary_base="https://scores24.live/en/table-tennis/h2h",
            client=client,
            rendered_fetch=rendered,
        )
        r1 = h2h.verify("Sulkowski, Karol", "Mugowski, Arkadiusz", selection="Mugowski, Arkadiusz")
        r2 = h2h.verify("Sulkowski, Karol", "Mugowski, Arkadiusz", selection="Sulkowski, Karol")
        h2h.close()
        assert r1.verified and not r1.auto_pass
        assert r1.match_count == 49
        assert "ogtabletennis:" in r1.reason
        # Second call hits cache — board fetched once
        assert fetches.count("https://ogtabletennis.com/matches") == 1
        assert r2.verified
        # Selection-specific note still updates from cache
        assert "24-" in r2.reason or "25-" in r2.reason


# Realistically escaped today payload (as served by Next.js RSC).
PONGDATA_TODAY_HTML = (
    "<html><body>today "
    r'{\"t\":1797108900,\"a\":\"Damian Fira\",\"b\":\"Mateusz Sikon\",\"meetings\":14,\"live\":false,\"href\":\"/players/h2h/fira-d-detuz356ou-vs-sikon-m-u3au1gjojy\"},'
    r'{\"t\":1797109200,\"a\":\"Dawid Pyrek\",\"b\":\"Grzegorz Mucha\",\"meetings\":9,\"live\":false,\"href\":\"/players/h2h/mucha-g-vqtqgx8md1-vs-pyrek-d-uryg6ldsdq\"},'
    r'{\"t\":1797109500,\"a\":\"Mateusz Misiak\",\"b\":\"Piotr Maruszak\",\"meetings\":58,\"live\":false,\"href\":\"/players/h2h/maruszak-p-78jhpha7dt-vs-misiak-m-3bpdqkfrkr\"},'
    r'{\"t\":1797110000,\"a\":\"Mateusz Woskowicz\",\"b\":\"Michal Minda\",\"meetings\":4,\"live\":false,\"href\":\"/players/h2h/minda-m-l9ppnj6hcw-vs-woskowicz-m-z1i9mq3u9z\"}'
    " </body></html>"
)

PONGDATA_H2H_MUCHA = """
<html><head>
<meta name="description" content="Grzegorz Mucha v Dawid Pyrek. Mucha leads 8–1 over 9 meetings."/>
</head><body>
<table>
<tr><th>Meetings</th><td>9</td></tr>
<tr><th>Series</th><td>Grzegorz Mucha leads 8–1</td></tr>
</table>
</body></html>
"""

PONGDATA_H2H_FIRA = """
<html><head>
<meta name="description" content="Damian Fira v Mateusz Sikon. Level at 7–7 over 14 meetings."/>
</head><body>
<table>
<tr><th>Meetings</th><td>14</td></tr>
<tr><th>Series</th><td>Level 7–7</td></tr>
</table>
</body></html>
"""

PONGDATA_H2H_MISIAK = """
<html><body>
<table>
<tr><th>Meetings</th><td>58</td></tr>
<tr><th>Series</th><td>Mateusz Misiak leads 37–21</td></tr>
</table>
</body></html>
"""

PONGDATA_H2H_WOSK = """
<html><body>
<table>
<tr><th>Meetings</th><td>4</td></tr>
<tr><th>Series</th><td>Michal Minda leads 3–1</td></tr>
</table>
</body></html>
"""

PONGDATA_MISIAK_MATCHES = """
<html><body>
<table>
<tr><th>Date</th><th>Opponent</th><th>Score</th></tr>
<tr class="win"><td>Dec 12, 2026</td><td>Karol Sulkowski C+ 12-10 11-9 11-4</td><td class="c"><b>3 – 0</b></td></tr>
<tr class="loss"><td>Dec 12, 2026</td><td>Mateusz Woskowicz C+ 14-16 9-11 8-11</td><td class="c"><b>0 – 3</b></td></tr>
<tr class="win"><td>Dec 12, 2026</td><td>Michal Minda B− 11-8 11-6 11-5</td><td class="c"><b>3 – 0</b></td></tr>
<tr class="loss"><td>Dec 5, 2026</td><td>Someone Else</td><td class="c"><b>0 – 3</b></td></tr>
</table>
</body></html>
"""


class TestPongdataParsing:
    def test_parse_today_and_find_fixtures(self) -> None:
        from tt_elite_bot.h2h import (
            find_pongdata_fixture,
            parse_pongdata_today,
            resolve_pongdata_player_id,
        )

        fixtures = parse_pongdata_today(PONGDATA_TODAY_HTML)
        assert len(fixtures) == 4
        pyrek = find_pongdata_fixture(
            fixtures, "Pyrek, Dawid", "Mucha, Grzegorz"
        )
        assert pyrek is not None
        assert pyrek.meetings == 9
        assert pyrek.href and "mucha-g" in pyrek.href
        assert resolve_pongdata_player_id(fixtures, "Mucha, Grzegorz")
        assert resolve_pongdata_player_id(fixtures, "Fira, Damian")
        assert resolve_pongdata_player_id(fixtures, "Misiak, Mateusz")
        assert resolve_pongdata_player_id(fixtures, "Woskowicz, Mateusz")

    def test_parse_h2h_series_leads_and_level(self) -> None:
        from tt_elite_bot.h2h import parse_pongdata_h2h_series

        mucha = parse_pongdata_h2h_series(
            PONGDATA_H2H_MUCHA, "Pyrek, Dawid", "Mucha, Grzegorz"
        )
        assert mucha == (1, 8, 9)  # SportyBet order: Pyrek then Mucha

        fira = parse_pongdata_h2h_series(
            PONGDATA_H2H_FIRA, "Fira, Damian", "Sikon, Mateusz"
        )
        assert fira == (7, 7, 14)

        misiak = parse_pongdata_h2h_series(
            PONGDATA_H2H_MISIAK, "Misiak, Mateusz", "Maruszak, Piotr"
        )
        assert misiak == (37, 21, 58)

    def test_parse_today_sweeps_only(self) -> None:
        from datetime import date

        from tt_elite_bot.h2h import parse_pongdata_player_matches

        rows = parse_pongdata_player_matches(
            PONGDATA_MISIAK_MATCHES,
            player_name="Misiak, Mateusz",
            player_id="misiak-m-3bpdqkfrkr",
            on_date=date(2026, 12, 12),
        )
        assert len(rows) == 3
        sweeps = [r for r in rows if r.score_player == 0 and r.score_opponent == 3]
        assert len(sweeps) == 1
        assert "Woskowicz" in sweeps[0].opponent

    def test_client_prefers_pongdata_over_ogtt(self) -> None:
        from tt_elite_bot.h2h import H2HClient

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/today"):
                return httpx.Response(200, text=PONGDATA_TODAY_HTML)
            if "mucha-g" in url and "pyrek-d" in url:
                return httpx.Response(200, text=PONGDATA_H2H_MUCHA)
            if "fira-d" in url:
                return httpx.Response(200, text=PONGDATA_H2H_FIRA)
            if "maruszak-p" in url:
                return httpx.Response(200, text=PONGDATA_H2H_MISIAK)
            if "minda-m" in url and "woskowicz" in url:
                return httpx.Response(200, text=PONGDATA_H2H_WOSK)
            return httpx.Response(403, text="Just a moment...")

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            pongdata_base="https://pongdata.com",
            client=client,
            rendered_fetch=lambda url: (_ for _ in ()).throw(
                AssertionError("ogtt should not be needed")
            ),
        )
        report = h2h.verify(
            "Pyrek, Dawid", "Mucha, Grzegorz", selection="Mucha, Grzegorz"
        )
        h2h.close()
        assert report.verified and not report.auto_pass
        assert report.source == "pongdata"
        assert report.match_count == 9
        assert "8-" in report.reason or "89%" in report.reason or "8/9" in report.reason.replace(
            " ", ""
        )
        # Selection-bound reason for Mucha
        assert "8-1" in report.reason or "89%" in report.reason

    def test_apply_pongdata_session_sweeps(self, ledger) -> None:
        from tt_elite_bot.h2h import H2HClient
        from tests.conftest import make_match

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("/today"):
                return httpx.Response(200, text=PONGDATA_TODAY_HTML)
            if "/players/misiak-m-3bpdqkfrkr/matches" in url:
                return httpx.Response(200, text=PONGDATA_MISIAK_MATCHES)
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        h2h = H2HClient(
            primary_base="https://ogtabletennis.com/matches",
            secondary_base="https://www.aiscore.com/head-to-head/table-tennis",
            pongdata_base="https://pongdata.com",
            client=client,
        )
        cands = [
            make_match(
                "Misiak, Mateusz",
                "Maruszak, Piotr",
                "Misiak, Mateusz",
                1.70,
                mid="id:1|a",
                game_id="1",
            )
        ]
        n = h2h.apply_pongdata_session_sweeps(ledger, cands)
        h2h.close()
        assert n >= 1
        assert ledger.was_swept_0_3("Misiak, Mateusz")
