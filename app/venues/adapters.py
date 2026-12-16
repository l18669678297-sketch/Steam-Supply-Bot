"""各平台适配器定义.

⚠ 签名模板与端点路径都是**通用形态**, 不是官方规范.
接真实平台时按该平台文档改字段顺序/算法, 然后用
    python -m app.venues.cli test buff
验证. 签名不对会明确报 "签名校验失败", 而不会静默失败.
"""
from __future__ import annotations

from decimal import Decimal

from app.venues.youpin_web import YoupinWebVenue
from app.venues.base import Cred, CredField, SignSpec, VenueAdapter

# ══════════════════════════════════════════════════════════
# BUFF（网易 BUFF 开放平台）
# ══════════════════════════════════════════════════════════
class BuffVenue(VenueAdapter):
    ven = "buff"
    name = "BUFF"
    base_url = "https://openapi.buff.163.com"
    docs = "https://open.163.com/docs/buff（开放平台白皮书）"
    note = "国内 CS2 饰品现货最深的市场，A 线首选货源"
    fields = [
        CredField("app_key", "App Key", "buff 分配的 app_key",
                  secret=False, hint="开放平台控制台可见，不是秘密"),
        CredField("app_secret", "App Secret", "只显示一次，务必保存",
                  secret=True, hint="泄露等于别人能用你的额度下单"),
        CredField("uid", "UID（可选）", "关联账号 uid",
                  secret=False, required=False,
                  hint="部分接口返回与账号绑定，填上更稳"),
    ]
    # BUFF 常见形态: md5(app_secret + app_key + timestamp + nonce) 后大写
    sign = SignSpec(
        algo="md5",
        template="{app_secret}{app_key}{timestamp}{nonce}",
        upper=True,
        position="query",
        param_name="sign",
        key_param="app_key",
        ts_param="timestamp",
        nonce_param="nonce",
        ts_unit="s",
    )
    test_path = "/openapi/market/goods/info"
    price_path = "/openapi/market/goods/sell_order"
    price_batch = 5
    price_unit = "yuan"     # BUFF 开放平台返回元（如 "123.45"）


# ══════════════════════════════════════════════════════════
# 悠悠有品
# ══════════════════════════════════════════════════════════
class YoupinVenue(VenueAdapter):
    ven = "youpin"
    name = "悠悠有品"
    base_url = "https://api.youpin898.com"
    docs = "悠悠有品开放平台文档"
    note = "手续费略低，走量品类有时比 BUFF 便宜"
    fields = [
        CredField("app_key", "App Key", "youpin 分配的 AppKey", secret=False),
        CredField("app_secret", "App Secret", "AppSecret", secret=True),
        CredField("token", "Access Token（可选）", "OAuth 模式才需要",
                  required=False, hint="部分接口用 token 而非签名"),
    ]
    sign = SignSpec(
        algo="hmac_sha256",
        template="{app_key}{timestamp}{nonce}{app_secret}",
        upper=False,
        position="header",
        param_name="X-Sign",
        key_param="AppKey",
        ts_param="Timestamp",
        nonce_param="Nonce",
        ts_unit="ms",
    )
    test_path = "/api/youpin/home/account"
    price_path = "/api/youpin/search/commodity"
    price_batch = 10


# ══════════════════════════════════════════════════════════
# C5GAME
# ══════════════════════════════════════════════════════════
class C5Venue(VenueAdapter):
    ven = "c5"
    name = "C5GAME"
    base_url = "https://openapi.c5game.com"
    docs = "C5GAME 开放平台文档"
    note = "库存深度中等，偶有独立低价"
    fields = [
        CredField("app_key", "App Key", "C5 分配的 appKey", secret=False),
        CredField("app_secret", "App Secret", "appSecret", secret=True),
    ]
    sign = SignSpec(
        algo="md5",
        template="{app_key}{timestamp}{app_secret}",
        upper=True,
        position="query",
        param_name="sign",
        key_param="appKey",
        ts_param="timestamp",
        nonce_param="nonce",
        ts_unit="s",
    )
    test_path = "/open/v1/user/info"
    price_path = "/open/v1/item/list"
    price_batch = 10


# ══════════════════════════════════════════════════════════
# IGXE
# ══════════════════════════════════════════════════════════
class IgxeVenue(VenueAdapter):
    ven = "igxe"
    name = "IGXE"
    base_url = "https://www.igxe.cn"
    docs = "IGXE 开放平台文档"
    note = "老平台，部分冷门贴纸只有它有货"
    fields = [
        CredField("app_key", "App Key", "IGXE 分配的 appkey", secret=False),
        CredField("app_secret", "App Secret", "appsecret", secret=True),
    ]
    sign = SignSpec(
        algo="md5",
        template="{app_key}{app_secret}{timestamp}",
        upper=False,
        position="query",
        param_name="sign",
        key_param="appkey",
        ts_param="timestamp",
        nonce_param="nonce",
        ts_unit="s",
    )
    test_path = "/openapi/user/info"
    price_path = "/openapi/product/list"
    price_batch = 10


# ══════════════════════════════════════════════════════════
# 自建 / 其他（通用签名）
# ══════════════════════════════════════════════════════════
class GenericVenue(VenueAdapter):
    ven = "custom"
    name = "自定义平台"
    base_url = ""
    docs = ""
    note = "填自己的 base_url 与签名规则，用来接任何 RPC 形态的供货商"
    fields = [
        CredField("base_url", "Base URL", "https://your-api.example.com",
                  secret=False),
        CredField("app_key", "App Key", "key", secret=False),
        CredField("app_secret", "App Secret", "secret", secret=True),
    ]
    sign = SignSpec()
    test_path = "/api/ping"
    price_path = "/api/price"


ALL_VENUES: list[VenueAdapter] = [
    BuffVenue(), YoupinVenue(), YoupinWebVenue(), C5Venue(), IgxeVenue(), GenericVenue(),
]

__all__ = ["BuffVenue", "YoupinVenue", "YoupinWebVenue", "C5Venue", "IgxeVenue", "GenericVenue", "ALL_VENUES"]
