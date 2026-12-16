"""cookie 解析与浏览器导入的单元测试."""
from __future__ import annotations

import pytest

from app.core.cookie_parse import (
    extract_steam_cookies, looks_like_cookie_header, parse_cookie_any,
)
from app.core.cookies import clean_cookie, diagnose, validate_format

LS = "76561198000000000%7C%7CeyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
SID = "deadbeefdeadbeefdeadbeef"
BID = "cafebabecafebabecafebabe"


class TestParseCookieAny:
    def test_plain_pairs(self):
        out = parse_cookie_any(f"steamLoginSecure={LS}; sessionid={SID}")
        assert out["steamLoginSecure"] == LS
        assert out["sessionid"] == SID

    def test_cookie_prefix(self):
        out = parse_cookie_any(f"Cookie: sessionid={SID}; browserid={BID}")
        assert out["sessionid"] == SID
        assert out["browserid"] == BID

    def test_multiline(self):
        text = f"steamLoginSecure={LS}\nsessionid={SID}\nbrowserid={BID}"
        out = parse_cookie_any(text)
        assert len(out) == 3

    def test_json_array(self):
        text = ('[{"name":"steamLoginSecure","value":"%s"},'
                '{"name":"sessionid","value":"%s"}]' % (LS, SID))
        out = parse_cookie_any(text)
        assert out["steamLoginSecure"] == LS
        assert out["sessionid"] == SID

    def test_json_object(self):
        out = parse_cookie_any('{"sessionid":"%s"}' % SID)
        assert out["sessionid"] == SID

    def test_quoted_pieces(self):
        text = f'"steamLoginSecure={LS}"; "sessionid={SID}"'
        out = parse_cookie_any(text)
        assert out["steamLoginSecure"] == LS
        assert out["sessionid"] == SID

    def test_value_contains_equals(self):
        """JWT 里可能有 '=' 填充，不能被截断."""
        v = "abc.def.ghi=="
        out = parse_cookie_any(f"steamLoginSecure={v}")
        assert out["steamLoginSecure"] == v

    def test_skips_cookie_attributes(self):
        out = parse_cookie_any(f"sessionid={SID}; Path=/; Domain=.steamcommunity.com; "
                               f"Secure; HttpOnly")
        assert set(out) == {"sessionid"}

    def test_empty(self):
        assert parse_cookie_any("") == {}
        assert parse_cookie_any("   ") == {}


class TestExtractSteamCookies:
    def test_full_header(self):
        text = (f"steamLoginSecure={LS}; sessionid={SID}; browserid={BID}; "
                f"timezoneOffset=28800,0")
        got, missing = extract_steam_cookies(text)
        assert not missing
        assert got["steamLoginSecure"] == LS
        assert got["sessionid"] == SID
        assert got["browserid"] == BID

    def test_missing_reports_which(self):
        got, missing = extract_steam_cookies(f"sessionid={SID}")
        assert missing == ["steamLoginSecure", "browserid"]

    def test_cleans_quotes(self):
        got, missing = extract_steam_cookies(f'"sessionid"="{SID}"')
        assert got.get("sessionid") == SID

    def test_empty(self):
        got, missing = extract_steam_cookies("")
        assert got == {}
        assert len(missing) == 3

    def test_looks_like(self):
        assert looks_like_cookie_header(f"steamLoginSecure={LS}")
        assert looks_like_cookie_header(
            f"a=1; sessionid={SID}; b=2; browserid={BID}")
        assert not looks_like_cookie_header("hello world")


class TestFormatValidation:
    def test_login_secure_ok(self):
        assert validate_format("steamLoginSecure", LS) is None

    def test_login_secure_decoded_pipe(self):
        v = LS.replace("%7C%7C", "||")
        assert validate_format("steamLoginSecure", v) is None

    def test_login_secure_bare_jwt(self):
        assert validate_format("steamLoginSecure",
                               "eyJhbGciOiJIUzI1NiJ9.aaa.bbb") is not None

    def test_sessionid_hex24(self):
        assert validate_format("sessionid", SID) is None
        assert validate_format("sessionid", "abc") is not None

    def test_browserid_hex24(self):
        assert validate_format("browserid", BID) is None
        assert validate_format("browserid", "12345") is not None

    def test_diagnose_short(self):
        assert diagnose("sessionid", "ab") is not None

    def test_clean_strips_noise(self):
        assert clean_cookie('  "sessionid=abc; Path=/"  ', "sessionid") == "abc"
        assert clean_cookie(".steamcommunity.com\tTRUE\t/\tTRUE\t0\tsessionid\txyz",
                            "sessionid") == "xyz"


class TestBrowserImportModule:
    def test_imports(self):
        from app.core import browser_import as bi

        assert bi.COOKIE_KEYS == ("steamLoginSecure", "sessionid", "browserid")
        assert len(bi.BROWSERS) >= 5

    def test_scan_result_shape(self):
        from app.core.browser_import import Found, ScanResult

        res = ScanResult()
        res.found.append(Found("Chrome", "Default", __import__("pathlib").Path("."),
                               __import__("pathlib").Path("."),
                               {"steamLoginSecure": "x" * 40,
                                "sessionid": SID, "browserid": BID}))
        d = res.as_dict()
        assert d["ok"] is True
        assert d["found"][0]["lengths"]["steamLoginSecure"] == 40

    def test_diag_hint_running(self):
        from app.core.browser_import import ScanResult, diag_hint

        res = ScanResult(running={"Chrome": 12})
        assert "Chrome" in diag_hint(res)
        assert "关掉" in diag_hint(res)

    def test_diag_hint_appbound(self):
        from app.core.browser_import import Found, ScanResult, diag_hint

        res = ScanResult()
        res.blocked.append(Found("Chrome", "Default", __import__("pathlib").Path("."),
                                 __import__("pathlib").Path("."),
                                 warning="sessionid: cookie 是 v20（App-Bound）"))
        h = diag_hint(res)
        assert "App-Bound" in h or "v20" in h


class TestCDPModule:
    def test_extract_prefers_community(self):
        from app.core.cdp_import import extract

        cookies = [
            {"name": "steamLoginSecure", "domain": ".store.steampowered.com",
             "value": "WRONG"},
            {"name": "steamLoginSecure", "domain": ".steamcommunity.com",
             "value": "RIGHT"},
            {"name": "sessionid", "domain": "steamcommunity.com", "value": SID},
            {"name": "irrelevant", "domain": ".steamcommunity.com", "value": "x"},
        ]
        got = extract(cookies)
        assert got["steamLoginSecure"] == "RIGHT"
        assert got["sessionid"] == SID
        assert "irrelevant" not in got

    def test_extract_empty(self):
        from app.core.cdp_import import extract

        assert extract([]) == {}
        assert extract([{"name": "x", "domain": "a.com", "value": "1"}]) == {}
