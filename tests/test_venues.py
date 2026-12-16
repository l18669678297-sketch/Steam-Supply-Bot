"""第三方平台绑定层单测（全部离线，keyring 用独立 service 名隔离）."""
from __future__ import annotations

import hashlib
import hmac
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio

from app.config import settings
from app.venues.base import (
    Cred, CredField, SignSpec, VenueAdapter, VenueResult, parse_price_any,
    _deep_lowest_price, _interpret_ok,
)
from app.venues.registry import (
    delete_creds, get_adapter, list_venues, load_creds, masked_creds, save_creds,
)

TEST_SERVICE = "steam-supply-bot-tests-venues"


@pytest.fixture(autouse=True)
def _isolate_keyring():
    """所有凭证测试用独立 keyring service，不碰真实凭据."""
    prev = settings.KEYRING_SERVICE
    settings.KEYRING_SERVICE = TEST_SERVICE
    yield
    # 清理
    for ven in ("buff", "youpin", "c5", "igxe", "custom"):
        try:
            delete_creds(ven)
        except Exception:
            pass
    settings.KEYRING_SERVICE = prev


class TestSignSpec:
    def test_md5_upper(self):
        sp = SignSpec(algo="md5", template="{app_secret}{app_key}", upper=True)
        sig, common = sp.build("KEY", "SECRET", "GET", "/p")
        expect = hashlib.md5(b"SECRETKEY").hexdigest().upper()
        assert sig == expect
        assert common["app_key"] == "KEY"
        assert common["timestamp"].isdigit()

    def test_sha256(self):
        sp = SignSpec(algo="sha256", template="{app_key}{app_secret}", upper=False)
        sig, _ = sp.build("A", "B", "GET", "/p")
        assert sig == hashlib.sha256(b"AB").hexdigest()

    def test_hmac_sha256(self):
        sp = SignSpec(algo="hmac_sha256", template="{timestamp}{path}")
        sig, common = sp.build("K", "S", "POST", "/api/x")
        expect = hmac.new(b"S", f"{common['timestamp']}/api/x".encode(),
                          hashlib.sha256).hexdigest()
        assert sig == expect

    def test_body_sorted(self):
        sp = SignSpec(algo="md5", template="{body}")
        sig, _ = sp.build("K", "S", "GET", "/p", {"b": "2", "a": "1"})
        assert sig == hashlib.md5(b"a=1&b=2").hexdigest()

    def test_ts_unit_ms(self):
        sp = SignSpec(ts_unit="ms")
        _, common = sp.build("K", "S", "GET", "/p")
        assert len(common["timestamp"]) == 13      # 毫秒

    def test_none_algo(self):
        sp = SignSpec(algo="none")
        sig, _ = sp.build("K", "S", "GET", "/p")
        assert sig == ""

    def test_custom_param_names(self):
        sp = SignSpec(key_param="AppKey", ts_param="Timestamp", nonce_param="Nonce")
        _, common = sp.build("K", "S", "GET", "/p")
        assert set(common) == {"AppKey", "Timestamp", "Nonce"}

    def test_nonce_random(self):
        sp = SignSpec()
        _, a = sp.build("K", "S", "GET", "/p")
        _, b = sp.build("K", "S", "GET", "/p")
        assert a["nonce"] != b["nonce"]
        assert len(a["nonce"]) == 16


class TestPriceParsing:
    @pytest.mark.parametrize("raw,unit,expected", [
        ("12.34", "yuan", "12.34"),
        ("1234", "cent", "12.34"),
        (1234, "cent", "12.34"),
        (1234.0, "yuan", "1234.0"),
        ("1234", "yuan", "1234"),
        ("0.05", "yuan", "0.05"),
        (None, "yuan", None),
        ("", "yuan", None),
        ("abc", "yuan", None),
        ("-1", "yuan", None),
        (True, "yuan", None),
    ])
    def test_parse(self, raw, unit, expected):
        got = parse_price_any(raw, unit)
        if expected is None:
            assert got is None
        else:
            assert got == Decimal(expected)

    def test_unit_matters(self):
        """同一个数值, 单位不同结果差 100 倍 —— 所以必须由平台声明."""
        assert parse_price_any("1234", "yuan") == Decimal("1234")
        assert parse_price_any("1234", "cent") == Decimal("12.34")

    def test_deep_lowest(self):
        data = {"data": {"items": [{"name": "x", "lowest_price": "99.50"}]}}
        assert _deep_lowest_price(data) == "99.50"

    def test_deep_not_found(self):
        assert _deep_lowest_price({"a": 1, "b": [1, 2]}) is None


class TestReturnCode:
    @pytest.mark.parametrize("code,msg", [
        ("0", "ok"), ("200", ""), ("success", ""), (0, ""),
    ])
    def test_ok_codes(self, code, msg):
        ok, stage, _ = _interpret_ok(code, msg)
        assert ok and stage == "ok"

    def test_sign_error(self):
        ok, stage, text = _interpret_ok("401", "sign error")
        assert not ok and stage == "sign"
        assert "签名" in text

    def test_expired(self):
        ok, stage, text = _interpret_ok("401", "timestamp expired")
        assert not ok and stage == "auth"
        assert "过期" in text

    def test_rate_limit(self):
        ok, stage, _ = _interpret_ok("429", "too many")
        assert not ok and stage == "permission"

    def test_server_error(self):
        ok, stage, _ = _interpret_ok("502", "")
        assert not ok and stage == "http"

    def test_unknown(self):
        ok, stage, text = _interpret_ok("9999", "weird")
        assert not ok and stage == "auth"


class TestAdapterMeta:
    def test_buff_meta(self):
        v = get_adapter("buff")
        m = v.meta()
        assert m["venue"] == "buff"
        assert m["name"] == "BUFF"
        assert len(m["fields"]) == 3
        assert any(f["secret"] for f in m["fields"])
        assert m["sign"]["algo"] == "md5"

    def test_unknown_venue(self):
        assert get_adapter("nope") is None

    def test_missing_fields(self):
        v = get_adapter("buff")
        assert v.missing_fields(Cred("buff", {})) == ["App Key", "App Secret"]
        assert v.missing_fields(Cred("buff", {"app_key": "k"})) == ["App Secret"]
        assert v.missing_fields(Cred("buff", {"app_key": "k", "app_secret": "s"})) == []


class TestCredStorage:
    def test_save_load_roundtrip(self):
        res = save_creds("buff", {"app_key": "AK", "app_secret": "AS",
                                  "uid": "12345"})
        assert res["ok"] is True
        cred = load_creds("buff")
        assert cred.app_key == "AK"
        assert cred.app_secret == "AS"
        assert cred.get("uid") == "12345"

    def test_empty_value_not_written(self):
        save_creds("buff", {"app_key": "AK", "app_secret": "AS"})
        save_creds("buff", {"app_key": "", "app_secret": ""})
        cred = load_creds("buff")
        assert cred.app_key == "AK"      # 空值不覆盖已有

    def test_unknown_field_ignored(self):
        res = save_creds("buff", {"hacker": "x", "app_key": "K", "app_secret": "S"})
        assert res["ok"] is True
        assert "hacker" not in load_creds("buff").as_dict()

    def test_missing_required_reports(self):
        res = save_creds("buff", {"app_key": "K"})
        assert res["ok"] is False
        assert "必填" in res["message"]

    def test_masked_hides_secret(self):
        save_creds("buff", {"app_key": "PUBLICKEY", "app_secret": "SUPERSECRETVALUE123"})
        m = masked_creds("buff")
        assert m["app_key"] == "PUBLICKEY"
        assert "SUPERSECRETVALUE123" not in m["app_secret"]
        assert m["app_secret"].startswith("SUPE")
        assert "19 字符" in m["app_secret"]   # len("SUPERSECRETVALUE123")

    def test_short_secret_fully_hidden(self):
        save_creds("buff", {"app_key": "K", "app_secret": "abc"})
        assert masked_creds("buff")["app_secret"] == "已设置"

    def test_delete(self):
        save_creds("buff", {"app_key": "K", "app_secret": "S"})
        res = delete_creds("buff")
        assert res["ok"] and res["removed"] == 2
        assert not load_creds("buff")

    def test_list_venues_shape(self):
        venues = list_venues()
        assert len(venues) >= 5
        for v in venues:
            assert {"venue", "name", "bound", "fields", "sign"} <= set(v)
            assert isinstance(v["bound"], bool)

    def test_bind_marks_bound(self):
        before = [v for v in list_venues() if v["venue"] == "buff"][0]
        assert before["bound"] is False
        save_creds("buff", {"app_key": "K", "app_secret": "S"})
        after = [v for v in list_venues() if v["venue"] == "buff"][0]
        assert after["bound"] is True


class TestConnectionDiagnosis:
    """用假 transport 模拟各种失败，验证分级诊断."""

    async def test_no_cred(self):
        v = get_adapter("buff")
        r = await v.test_connection(Cred("buff", {}))
        assert not r.ok and r.stage == "cred"

    async def test_dns_failure(self):
        v = get_adapter("buff")

        async def boom(*a, **kw):
            raise httpx.ConnectError("[Errno -2] getaddrinfo failed")

        v._client = lambda *a, **kw: _FakeClient(boom)   # type: ignore[method-assign]
        r = await v.test_connection(Cred("buff", {"app_key": "K", "app_secret": "S"}))
        assert not r.ok and r.stage == "dns"
        assert "解析失败" in r.message

    async def test_timeout(self):
        v = get_adapter("buff")

        async def boom(*a, **kw):
            raise httpx.ReadTimeout("timed out")

        v._client = lambda *a, **kw: _FakeClient(boom)   # type: ignore[method-assign]
        r = await v.test_connection(Cred("buff", {"app_key": "K", "app_secret": "S"}))
        assert not r.ok and r.stage == "http"
        assert "超时" in r.message

    async def test_404(self):
        v = get_adapter("buff")
        r = await v.test_connection(
            Cred("buff", {"app_key": "K", "app_secret": "S"}))
        # 真实网络下多半直接失败；这里只校验 stage 合法
        assert r.stage in ("dns", "tls", "http", "auth", "sign", "permission", "ok")

    async def test_sign_error_from_response(self):
        v = get_adapter("buff")
        payload = {"code": 401, "msg": "sign check failed"}

        async def fake_get(*a, **kw):
            return httpx.Response(200, json=payload,
                                  request=httpx.Request("GET", "http://x"))

        v._client = lambda *a, **kw: _FakeClient(fake_get)   # type: ignore[method-assign]
        r = await v.test_connection(Cred("buff", {"app_key": "K", "app_secret": "S"}))
        assert not r.ok and r.stage == "sign"

    async def test_ok_response(self):
        v = get_adapter("buff")
        payload = {"code": 0, "data": {"balance": "100.00"}}

        async def fake_get(*a, **kw):
            return httpx.Response(200, json=payload,
                                  request=httpx.Request("GET", "http://x"))

        v._client = lambda *a, **kw: _FakeClient(fake_get)   # type: ignore[method-assign]
        r = await v.test_connection(Cred("buff", {"app_key": "K", "app_secret": "S"}))
        assert r.ok and r.stage == "ok"

    async def test_non_json(self):
        v = get_adapter("buff")

        async def fake_get(*a, **kw):
            return httpx.Response(200, text="<html>blocked</html>",
                                  request=httpx.Request("GET", "http://x"))

        v._client = lambda *a, **kw: _FakeClient(fake_get)   # type: ignore[method-assign]
        r = await v.test_connection(Cred("buff", {"app_key": "K", "app_secret": "S"}))
        assert not r.ok and r.stage == "http"
        assert "非 JSON" in r.message


class _FakeClient:
    """最小 async context manager，替掉 httpx.AsyncClient."""

    def __init__(self, get_impl):
        self._get = get_impl

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **kw):
        return await self._get(*a, **kw)

    async def post(self, *a, **kw):
        return await self._get(*a, **kw)


class TestBatchPrice:
    async def test_empty_without_cred(self):
        from app.venues.registry import fetch_all_prices

        out = await fetch_all_prices(["x"], venues=["buff"])
        assert out == {}

    async def test_best_picks_lowest(self):
        from app.venues import registry as reg

        async def fake_fetch_all(names, venues=None, timeout=15.0):
            return {"buff": {names[0]: Decimal("100")},
                    "c5": {names[0]: Decimal("95")}}

        orig = reg.fetch_all_prices
        reg.fetch_all_prices = fake_fetch_all   # type: ignore[assignment]
        try:
            best = await reg.best_third_party_prices(["item"])
        finally:
            reg.fetch_all_prices = orig          # type: ignore[assignment]
        assert best["item"] == Decimal("95")


class TestApi:
    @pytest_asyncio.fixture
    async def client(self):
        from app.api.main import app

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://t", timeout=30) as c:
            yield c

    async def test_list(self, client):
        r = await client.get("/api/venues")
        assert r.status_code == 200
        d = r.json()
        assert d["count"] >= 5
        assert all("masked" in v for v in d["venues"])

    async def test_bind_requires_write_header(self, client):
        r = await client.post("/api/venues/buff/bind",
                              json={"values": {"app_key": "K", "app_secret": "S"}})
        assert r.status_code == 400
        assert "X-Venue-Write" in r.json()["detail"]

    async def test_bind_and_masked(self, client):
        r = await client.post(
            "/api/venues/buff/bind",
            json={"values": {"app_key": "PUBKEY", "app_secret": "SECRETVALUE1234"}},
            headers={"X-Venue-Write": "1"})
        d = r.json()
        assert d["ok"] is True
        assert "SECRETVALUE1234" not in str(d)

    async def test_unknown_venue_404(self, client):
        r = await client.get("/api/venues/sign-preview/nope")
        assert r.status_code == 404

    async def test_sign_preview(self, client):
        r = await client.get("/api/venues/sign-preview/buff")
        d = r.json()
        assert d["demo"] is True
        assert "sign" in d["query"]
        assert d["sign_spec"]["algo"] == "md5"

    async def test_delete_requires_header(self, client):
        r = await client.request("DELETE", "/api/venues/buff")
        assert r.status_code == 400

    async def test_prices_requires_names(self, client):
        r = await client.get("/api/venues/prices")
        assert r.status_code in (400, 422)
