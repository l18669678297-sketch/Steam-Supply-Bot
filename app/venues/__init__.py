"""第三方平台（BUFF / 悠悠有品 / C5 / IGXE）接入层.

设计要点
--------
1. **凭证只进 keyring**：app_key / app_secret 落 Windows 凭据管理器，
   不写 .env、不写 accounts.json、不进日志（logging 层已统一脱敏）。
2. **签名规则参数化**：各家开放平台的签名拼接顺序不同，且会随版本变。
   这里把「用哪些字段、什么顺序、什么算法、是否大写」做成可配置的
   `SignSpec`，改配置就能适配，不用改代码。
3. **测试连接分级诊断**：DNS / TLS / 401 / 签名错 / 权限不足 / 限流
   分别给出不同结论，避免"绑定失败"这种无信息量的一句话。
4. **价格源可插拔**：`VenueAdapter.fetch_prices()` 的返回值直接喂给
   `strategy.signals.ThirdPartyFeed`，替换掉 A 线现在用的
   「Steam 价 × (1-discount)」近似估算。

关于签名
--------
本包里的默认签名模板是**通用形态**，不是任何一家的官方规范。
接真实平台时，按该平台文档把 `VenueSpec.sign` 里的字段顺序/算法改对，
然后跑 `python -m app.venues.cli test <venue>` 验证。
签名不对时接口通常返回 401 / 1001 之类的"鉴权失败"，`test` 会明确指出。
"""
from __future__ import annotations

from app.venues.base import (
    Cred, CredField, SignSpec, VenueAdapter, VenueError, VenueResult,
)
from app.venues.registry import (
    REGISTRY, delete_creds, fetch_all_prices, get_adapter, list_venues, load_creds,
    masked_creds, save_creds,
)

__all__ = [
    "Cred", "CredField", "SignSpec", "VenueAdapter", "VenueError", "VenueResult",
    "REGISTRY", "get_adapter", "list_venues", "load_creds", "save_creds",
    "delete_creds", "masked_creds", "fetch_all_prices",
]
