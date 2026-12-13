"""官网目录接口：三条产品线、统一国家清单、未登录不含价格（2026-11-09 口径）。

产品线：静态住宅IP / 社媒运营专线 / 直播专线。
- 三条线的国家列表完全一致（全部启用地区），缺报价的国家显示为 null 而不是消失；
- 未登录（/public/catalog）不返回任何金额与 offer；
- 登录后（/catalog）返回起价、逐地区逐规格报价，价格全部来自数据库；
- 直播按规格（手机/电脑）拆分类，官网上合并到一条线里用 spec 区分。
"""
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import create_access_token, hash_password
from app.db import get_db
from app.main import app
from app.models import CatalogListing, Customer, Product, Region, RetailPriceRule, User
from app.models.base import Base
from app.services.registration_service import rate_limiter
from app.services.session_service import create_session


def add_product(db, region, category, label, price, billing_days=30, in_stock=True):
    db.add(Product(name=f"{region.name} {label} {billing_days}天", product_type=label, price=price,
                   billing_days=billing_days, region_id=region.id,
                   resource_category=category, is_in_stock=in_stock, is_active=True))


@pytest.fixture()
def api():
    rate_limiter.clear()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()

    us = Region(name="美国", country_code="US")
    jp = Region(name="日本", country_code="JP")
    de = Region(name="德国", country_code="DE")
    fr = Region(name="法国", country_code="FR")   # 一点报价都没有的国家
    db.add_all([us, jp, de, fr])
    db.flush()
    for category, country_code, price in (
        ("static_residential", "US", 60), ("static_residential", "JP", 85),
        ("social_media", "US", 95), ("social_media", "JP", 123),
        ("live_stream_mobile", "US", 600), ("live_stream_pc", "US", 1100),
    ):
        db.add(RetailPriceRule(resource_category=category, country_code=country_code,
                               billing_days=30, unit_price=Decimal(price), source_version="test"))
    # 美国、日本有住宅价；德国故意没有 → 仍应出现在列表里，价格为 null
    add_product(db, us, "static_residential", "静态住宅IP", 60)
    add_product(db, jp, "static_residential", "静态住宅IP", 85)
    add_product(db, us, "social_media", "社媒运营专线", 95)
    add_product(db, jp, "social_media", "社媒运营专线", 123)
    add_product(db, us, "live_stream_mobile", "直播专线（手机）", 600)
    add_product(db, us, "live_stream_pc", "直播专线（电脑）", 1100)
    # 固定价老商品不应出现在官网三条线里
    db.add(Product(name="香港直播专线", product_type="直播线路", price=199, billing_days=30,
                   region_id=us.id, is_active=True, is_in_stock=True))
    # 停用商品不出现
    add_product(db, de, "static_residential", "静态住宅IP", 85, in_stock=False)

    # 人工上架制：官网只展示管理员明确上架的格子（法国一个都没上架）。
    for line, region in (("residential", us), ("residential", jp), ("residential", de),
                         ("social", us), ("social", jp), ("live", us)):
        db.add(CatalogListing(pool_id=None, line_code=line, region_id=region.id,
                              status="listed", reason="测试回填"))

    customer_user = User(username="cust", password_hash=hash_password("Customer_123456"),
                         role="customer", display_name="客户")
    db.add(customer_user)
    db.flush()
    db.add(Customer(name="客户一", email="c@test.com", user_id=customer_user.id))
    db.commit()
    session_row, _ = create_session(db, customer_user)
    db.commit()
    headers = {"Authorization": f"Bearer {create_access_token(customer_user.id, customer_user.role, session_row.id, customer_user.auth_version)}"}

    def override_db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    yield {"client": TestClient(app), "headers": headers, "db": db}
    app.dependency_overrides.clear()
    rate_limiter.clear()


def test_sale_counts_use_listed_quotable_stock_not_display_cache(api):
    """启用不等于在售；公开金额为空也不能把真正能下单的商品漏掉。"""
    db = api["db"]
    initial = api["client"].get("/api/public/catalog").json()
    assert (initial["product_count"], initial["region_count"]) == (6, 2)
    regions = {region.country_code: region for region in db.query(Region)}
    # 德国有缓存价和库存但只有 90 天价，法国有真实月价但未上架。
    db.query(Product).filter_by(region_id=regions["DE"].id).update({"is_in_stock": True})
    add_product(db, regions["FR"], "static_residential", "住宅", 55)
    add_product(db, regions["US"], "static_residential", "异常周期", 10, billing_days=15)
    for country, days in [("DE", 90), ("FR", 30)]:
        db.add(RetailPriceRule(resource_category="static_residential", country_code=country,
                               billing_days=days, unit_price=Decimal(55), source_version="test"))
    db.query(Product).filter_by(resource_category="live_stream_mobile").update({"is_in_stock": False})
    db.query(Product).filter_by(resource_category="social_media", region_id=regions["US"].id).update({"is_active": False})
    regions["JP"].is_active = False
    db.commit()
    for path, headers in [("/api/public/catalog", {}), ("/api/catalog", api["headers"])]:
        body = api["client"].get(path, headers=headers).json()
        assert (body["product_count"], body["region_count"]) == (2, 1)
        lines = {line["code"]: line for line in body["lines"]}
        assert lines["social"]["sellable_periods"] == []
        assert lines["residential"]["sellable_periods"] == [30, 90, 180, 360]
        assert lines["live"]["sellable_min_price"] == (1100 if headers else None)
        if not headers:
            assert all(line["sellable_min_price"] is None for line in body["lines"])
        sellable = [(line["code"], region["country_code"], offer["spec"]) for line in body["lines"]
                    for region in line["regions"] for offer in region["offers"] if offer["purchasable"]]
        assert sellable == [("residential", "US", None), ("live", "US", "电脑")]


def test_no_listings_means_zero_sales_counts_even_with_enabled_products(api):
    db = api["db"]
    db.query(CatalogListing).delete()
    db.commit()
    body = api["client"].get("/api/public/catalog").json()
    assert body["product_count"] == body["region_count"] == 0
    assert all(not line["regions"] for line in body["lines"])


def test_public_catalog_has_three_lines_and_no_prices(api):
    response = api["client"].get("/api/public/catalog")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["price_visible"] is False
    codes = [line["code"] for line in body["lines"]]
    assert codes == ["residential", "social", "live"]
    # 人工上架制：没有上架记录的国家不出现（法国没有商品也没上架）。
    # 副作用是三条线不再共用同一份国家清单：每条线只列出自己上架且有商品的国家。
    expected_regions = {
        "residential": {"美国", "日本", "德国"},  # 德国停售但仍有商品行
        "social": {"美国", "日本"},
        "live": {"美国"},
    }
    for line in body["lines"]:
        names = {region["name"] for region in line["regions"]}
        assert names == expected_regions[line["code"]]
        assert line["region_count"] == len(expected_regions[line["code"]])
        assert "法国" not in names
        assert line["min_price"] is None
        for region in line["regions"]:
            assert region["min_price"] is None
            # 未登录也要能选产品/国家/规格，所以 offer 结构照发，只把金额抹掉。
            assert region["offers"]
            assert all(offer["unit_price"] is None for offer in region["offers"])
            assert all(offer["product_id"] and offer["billing_days"] for offer in region["offers"])


def test_public_catalog_detail_hides_price_too(api):
    response = api["client"].get("/api/public/catalog/residential")
    assert response.status_code == 200
    body = response.json()
    assert body["min_price"] is None
    assert all(
        region["min_price"] is None
        and region["offers"]
        and all(offer["unit_price"] is None for offer in region["offers"])
        for region in body["regions"]
    )
    assert body["periods"] == [30, 90, 180, 360]


def test_signed_in_catalog_exposes_prices(api):
    response = api["client"].get("/api/catalog", headers=api["headers"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["price_visible"] is True
    lines = {line["code"]: line for line in body["lines"]}
    assert lines["residential"]["min_price"] == 60.0
    residential_regions = {region["name"]: region for region in lines["residential"]["regions"]}
    assert residential_regions["美国"]["min_price"] == 60.0
    assert residential_regions["日本"]["min_price"] == 85.0
    # 没有上架记录的国家不出现在列表里，而不是出现后标"暂无报价"
    assert "法国" not in residential_regions
    # 有商品但停售：价格仍然展示，国家标记为不可下单
    assert residential_regions["德国"]["min_price"] == 85.0
    assert residential_regions["德国"]["in_stock"] is False


def test_live_line_merges_two_specs(api):
    line = api["client"].get("/api/catalog/live", headers=api["headers"]).json()
    assert line["min_price"] == 600.0
    us = next(region for region in line["regions"] if region["name"] == "美国")
    offers = {offer["spec"]: offer["unit_price"] for offer in us["offers"]}
    assert offers == {"手机": 600.0, "电脑": 1100.0}


def test_unknown_line_is_404(api):
    assert api["client"].get("/api/public/catalog/not-exist").status_code == 404


def test_catalog_requires_auth_for_prices(api):
    # 未登录访问登录版接口必须 401，不能靠前端藏
    assert api["client"].get("/api/catalog").status_code == 401


def test_residential_line_is_the_native_ip_one(api):
    """业务口径：官网那条住宅线卖的是运营商原生 IP（ISP 原生），不是机房伪装住宅。

    分类的中文名必须能说清这件事——后台运营看到"普通"会以为它是机房改的，
    于是不敢卖或卖错；客户侧看到的仍是短名"静态住宅IP"。
    """
    from app.data.site_catalog import CATEGORY_LABELS
    from app.services.supplier_service import RESOURCE_CATEGORY_CODES

    assert RESOURCE_CATEGORY_CODES["static_residential"] == "静态住宅原生IP"
    # 客户端短名不变，商品名与官网标题都用它
    assert CATEGORY_LABELS["static_residential"] == "静态住宅IP"

    line = api["client"].get("/api/catalog/residential", headers=api["headers"]).json()
    assert line["name"] == "静态住宅IP"
    assert line["subtitle"] == "运营商原生 IP（ISP 原生），非机房伪装住宅"


def test_only_the_residential_native_category_is_sold(api):
    """官网只上架静态住宅原生 IP 这一条：历史分类（本土原生/ISP/机房）不进目录。"""
    from app.data.site_catalog import ACTIVE_CATEGORIES

    assert ACTIVE_CATEGORIES == {
        "static_residential", "social_media", "live_stream_mobile", "live_stream_pc",
    }
    catalog = api["client"].get("/api/catalog", headers=api["headers"]).json()
    # 三条线，不多不少
    assert [line["code"] for line in catalog["lines"]] == ["residential", "social", "live"]


def test_regions_carry_continent_for_buy_page_filter(api):
    """购买页按大洲分栏：后端下发 continent，未知国家归 other 而不是猜。"""
    response = api["client"].get("/api/public/catalog")
    assert response.status_code == 200, response.text
    body = response.json()

    residential = next(line for line in body["lines"] if line["code"] == "residential")
    continents = {item["country_code"]: item["continent"] for item in residential["regions"]}
    assert continents["US"] == "north_america"
    assert continents["JP"] == "asia"
    assert continents["DE"] == "europe"
    # 没有国家码的历史地区不能被硬塞进某个洲
    assert all(value for value in continents.values())


def test_regions_carry_popularity_for_ordering(api):
    """购买页按热度排：美国最高，长尾最低，未知国家不高于任何已知国家。"""
    response = api["client"].get("/api/public/catalog")
    assert response.status_code == 200, response.text
    residential = next(line for line in response.json()["lines"] if line["code"] == "residential")
    scores = {item["country_code"]: item["popularity"] for item in residential["regions"]}
    assert scores["US"] == 100
    # 梯队关系要能排出顺序：美国最高，德国高于日本（fixture 里只有这三个国家有分）
    assert scores["US"] > scores["DE"] > scores["JP"]
    assert all(value > 0 for value in scores.values())
