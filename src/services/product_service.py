from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only, raiseload, selectinload

from src.core.config import settings
from src.core.change_logging import record_change
from src.models import (
  Attribute,
  AttributeOption,
  Category,
  Discount,
  DiscountProduct,
  Offer,
  Product,
  ProductAttribute,
  ProductVariant,
)
from src.models.settings import SettingsKeys
from src.exceptions import JSRError

from .server_settings import ServerSettings


DEFAULT_PAGE_LIMIT = 20
MAX_PAGE_LIMIT = 100
STOCK_ATTRIBUTE_NAMES = {
  "fixation": "Фиксация",
  "cuts": "Грани",
  "size": "Размер",
  "color": "Цвет",
  "form": "Форма",
}


def category_tree(seed, *, ancestors=False):
  """Select starting categories and every reachable ancestor or descendant."""
  tree = select(Category.id, Category.parent_id).where(Category.id.in_(seed)).cte(recursive=True)
  edge = Category.id == tree.c.parent_id if ancestors else Category.parent_id == tree.c.id
  tree = tree.union(select(Category.id, Category.parent_id).join(tree, edge))
  return select(tree.c.id)


class ProductService:
  server_settings = ServerSettings

  def __init__(self, session: AsyncSession) -> None:
    self.session = session

  @classmethod
  async def get_stock(
    cls,
    session: AsyncSession,
    page: int,
    page_size: int | None = None,
    **filters,
  ) -> dict[str, Any]:
    return await cls(session)._get_stock(page, page_size=page_size, **filters)

  @classmethod
  async def get_stock_availability(
    cls,
    session: AsyncSession,
    **filters,
  ) -> dict[str, Any]:
    return await cls(session)._get_stock_availability(**filters)

  @classmethod
  async def get_products(
    cls,
    session: AsyncSession,
    page: int,
    fetch_all: bool = False,
    page_size: int | None = None,
    search: str | None = None,
    sort_by: str | None = None,
    sort_direction: str = "asc",
    **filters,
  ) -> dict[str, Any]:
    return await cls(session)._get_products(
      page,
      fetch_all=fetch_all,
      page_size=page_size,
      search=search,
      sort_by=sort_by,
      sort_direction=sort_direction,
      **filters,
    )

  @classmethod
  async def get_product_stats(cls, session: AsyncSession) -> dict[str, int | float]:
    return await cls(session)._get_product_stats()
  
  @classmethod
  async def get_product(cls, session: AsyncSession, id) -> dict[str, Any]:
    return await cls(session)._get_product(id)
  
  @classmethod
  async def get_attributes(cls, session: AsyncSession, **kwargs) -> dict[str, Any]:
    return await cls(session)._get_attrs(**kwargs)

  @classmethod
  async def patch_attribute_options(cls, session: AsyncSession, items, actor_uid: str | None = None) -> dict[str, Any]:
    service = cls(session)
    ids = [item.id for item in items]
    options = (await session.scalars(
      select(AttributeOption).options(raiseload("*")).where(AttributeOption.id.in_(ids))
    )).all()
    options_by_id = {option.id: option for option in options}
    missing_ids = sorted(set(ids) - options_by_id.keys())
    if missing_ids:
      raise JSRError("not_found", message=f"Attribute options not found: {', '.join(map(str, missing_ids))}")
    for item in items:
      options_by_id[item.id].label = item.label
    await session.commit()
    await record_change(session, "attribute_options.updated", payload={"ids": ids}, actor_uid=actor_uid)
    return await service._get_attrs()

  async def _get_products(
    self,
    page: int,
    fetch_all: bool = False,
    page_size: int | None = None,
    search: str | None = None,
    sort_by: str | None = None,
    sort_direction: str = "asc",
    **filters,
  ) -> dict[str, Any]:
    resolved_page_size = self._pagination(page, page_size)
    limit = None if fetch_all else resolved_page_size
    conditions = []
    if "archived" in filters:
      conditions.append(Product.archived.is_(bool(filters["archived"])))
    conditions, matched_count = await self._reusable_search_conditions(search, conditions)
    total_items = matched_count
    if total_items is None:
      total_items = int(await self.session.scalar(select(func.count(Product.id)).where(*conditions)) or 0)
    total_pages = max(1, (total_items + resolved_page_size - 1) // resolved_page_size)

    query = (
      select(Product)
      .where(*conditions)
      .options(*self._product_loaders())
    )
    query = self._apply_product_sort(query, sort_by, sort_direction)
    if limit is not None:
      query = query.offset(page * limit).limit(limit)
    products = (await self.session.execute(query)).scalars().all()
    return await self._response(
      products,
      page,
      page_size=resolved_page_size,
      public=False,
      total_items=total_items,
      total_pages=total_pages,
      has_next_page=limit is not None and page + 1 < total_pages,
    )

  async def _get_product_stats(self) -> dict[str, int | float]:
    products_count = int(await self.session.scalar(select(func.count(Product.id))) or 0)
    variants_count = float(await self.session.scalar(select(func.coalesce(func.sum(Offer.quantity), 0.0))) or 0)
    return {"products_count": products_count, "variants_count": variants_count}

  @staticmethod
  def _product_search_conditions(search: str | None) -> list[Any]:
    terms = dict.fromkeys((search or "").lower().split())
    conditions = []
    for term in terms:
      pattern = f"%{term}%"
      option_match = or_(
        func.lower(AttributeOption.value).like(pattern),
        func.lower(AttributeOption.label).like(pattern),
      )
      matching_options = select(AttributeOption.id).where(option_match)
      attribute_variants = select(ProductAttribute.variant_id).where(ProductAttribute.option_id.in_(matching_options))
      matching_variants = select(ProductVariant.product_id).where(or_(
        func.lower(ProductVariant.name).like(pattern),
        func.lower(ProductVariant.sku).like(pattern),
        func.lower(ProductVariant.code).like(pattern),
        func.lower(ProductVariant.external_code).like(pattern),
        ProductVariant.id.in_(attribute_variants),
      )).correlate(None)
      conditions.append(or_(
        func.lower(Product.name).like(pattern),
        func.lower(Product.sku).like(pattern),
        func.lower(Product.code).like(pattern),
        func.lower(Product.external_code).like(pattern),
        func.lower(Product.description).like(pattern),
        Product.id.in_(matching_variants),
      ))
    return conditions

  async def _reusable_search_conditions(self, search, base_conditions):
    conditions = [*base_conditions, *self._product_search_conditions(search)]
    if not search or not search.strip():
      return conditions, None
    # Reuse small result sets across counts/facets without an unbounded IN list.
    limit = 500
    ids = (await self.session.scalars(select(Product.id).where(*conditions).limit(limit + 1))).all()
    if len(ids) > limit:
      return conditions, None
    return [Product.id.in_(ids)], len(ids)

  @staticmethod
  def _apply_product_sort(query, sort_by: str | None, sort_direction: str):
    direction = "desc" if sort_direction == "desc" else "asc"
    if sort_by == "category":
      query = query.join(Product.category)
      expression = func.lower(Category.name)
    elif sort_by == "price":
      expression = (
        select(func.min(Offer.amount))
        .join(ProductVariant, ProductVariant.id == Offer.variant_id)
        .where(ProductVariant.product_id == Product.id)
        .correlate(Product)
        .scalar_subquery()
      )
    elif sort_by == "amount":
      expression = (
        select(func.coalesce(func.sum(Offer.quantity), 0.0))
        .join(ProductVariant, ProductVariant.id == Offer.variant_id)
        .where(ProductVariant.product_id == Product.id)
        .correlate(Product)
        .scalar_subquery()
      )
    elif sort_by == "status":
      expression = Product.archived
    elif sort_by == "name":
      expression = func.lower(Product.name)
    else:
      return query.order_by(Product.archived, Product.name, Product.id)
    ordered_expression = expression.desc() if direction == "desc" else expression.asc()
    return query.order_by(ordered_expression, Product.id)
  
  @staticmethod
  def _product_loaders(variant_condition=None):
    variants = Product.variants if variant_condition is None else Product.variants.and_(variant_condition)
    return (
      raiseload("*"),
      load_only(Product.id, Product.uuid, Product.sku, Product.name, Product.description,
                Product.archived, Product.category_id),
      joinedload(Product.category),
      selectinload(variants).load_only(
        ProductVariant.id, ProductVariant.uuid, ProductVariant.product_id, ProductVariant.sku,
        ProductVariant.name, ProductVariant.archived, ProductVariant.image_key,
      ).options(
        joinedload(ProductVariant.offer),
        selectinload(ProductVariant.attributes)
          .load_only(ProductAttribute.id, ProductAttribute.variant_id, ProductAttribute.option_id)
          .selectinload(ProductAttribute.option).joinedload(AttributeOption.attribute),
      ),
    )

  async def _get_product(self, id: int) -> dict:
    product = await Product.first(
      self.session,
      id=id,
      relationships=["category", "variants.attributes.option.attribute", "variants.offer"],
    )
    if not product: raise JSRError('not_found', message=f'Product[{id}] is not found!')
    item = self._serialize(product, True, await self._discounts([product]))
    if item is None:
      raise JSRError('not_found', message=f'Product[{id}] is not available!')
    return item

  async def _get_stock(self, page: int, page_size: int | None = None, search: str | None = None, **filters) -> dict[str, Any]:
    limit = self._pagination(page, page_size)
    normalized_filters = self._normalize_stock_filters(filters)
    variant_condition = self._stock_variant_condition(normalized_filters)
    product_conditions = [Product.archived.is_(False), *self._product_search_conditions(search)]
    categories = normalized_filters.get("category", [])
    if categories:
      category_filter = Product.category_id.in_(category_tree(categories))
      product_conditions.append(category_filter)

    color_keys = (
      select(ProductVariant.product_id, func.min(AttributeOption.value_sort_key).label("color_key"))
      .join(ProductAttribute, ProductAttribute.variant_id == ProductVariant.id)
      .join(AttributeOption, AttributeOption.id == ProductAttribute.option_id)
      .join(Attribute, Attribute.id == AttributeOption.attribute_id)
      .where(Attribute.name == STOCK_ATTRIBUTE_NAMES["color"], variant_condition)
      .group_by(ProductVariant.product_id)
    )
    if categories:
      # Do not aggregate colors outside the requested category tree.
      color_keys = color_keys.join(Product, Product.id == ProductVariant.product_id).where(
        Product.archived.is_(False), category_filter,
      )
    color_keys = color_keys.subquery()

    # Only IDs need sorting. Avoid loading all variants of the lookahead product.
    eligible_products = select(ProductVariant.product_id).where(variant_condition)
    query = (
      select(Product.id)
      .where(*product_conditions, Product.id.in_(eligible_products))
      .outerjoin(color_keys, color_keys.c.product_id == Product.id)
      .order_by(func.coalesce(color_keys.c.color_key, b'1'), Product.name, Product.id)
      .offset(page * limit)
      .limit(limit + 1)
    )
    ids = (await self.session.scalars(query)).all()
    page_ids = ids[:limit]
    products = []
    if page_ids:
      rows = await self.session.scalars(
        select(Product)
        .where(Product.id.in_(page_ids))
        .options(*self._product_loaders(variant_condition))
        .execution_options(populate_existing=True)
      )
      by_id = {product.id: product for product in rows}
      products = [by_id[key] for key in page_ids if key in by_id]
    return await self._response(products, page, limit, public=True, has_next_page=len(ids) > limit)

  async def _get_stock_availability(self, search: str | None = None, **filters) -> dict[str, Any]:
    normalized_filters = self._normalize_stock_filters(filters)
    available: dict[str, list[str]] = {}
    search_conditions, matched_count = await self._reusable_search_conditions(search, [Product.archived.is_(False)])
    if matched_count == 0:
      return {"available": {name: [] for name in ("category", *STOCK_ATTRIBUTE_NAMES)}, "k9_category_ids": []}

    for filter_name in ("category", *STOCK_ATTRIBUTE_NAMES):
      excluded = {filter_name}
      if filter_name == "category":
        excluded.update({"cuts", "form"})
      variant_condition = self._stock_variant_condition(normalized_filters, excluded)
      product_conditions = [
        *search_conditions,
        ProductVariant.archived.is_(False),
        variant_condition,
      ]
      categories = normalized_filters.get("category", [])
      if categories and "category" not in excluded:
        product_conditions.append(Product.category_id.in_(category_tree(categories)))

      if filter_name == "category":
        query = (
          select(Product.category_id)
          .join(ProductVariant, ProductVariant.product_id == Product.id)
          .where(*product_conditions)
          .distinct()
          .order_by(Product.category_id)
        )
        available[filter_name] = [str(value) for value in (await self.session.scalars(category_tree(query, ancestors=True))).all()]
        continue

      attribute_name = STOCK_ATTRIBUTE_NAMES[filter_name]
      query = (
        select(AttributeOption.value)
        .join(ProductAttribute, ProductAttribute.option_id == AttributeOption.id)
        .join(ProductVariant, ProductVariant.id == ProductAttribute.variant_id)
        .join(Product, Product.id == ProductVariant.product_id)
        .join(Attribute, Attribute.id == AttributeOption.attribute_id)
        .where(Attribute.name == attribute_name, *product_conditions)
        .distinct()
        .order_by(AttributeOption.value)
      )
      available[filter_name] = list((await self.session.scalars(query)).all())

    k9_condition = self._attribute_condition("fixation", ["k9"])
    k9_categories_query = (
      select(Product.category_id)
      .join(ProductVariant, ProductVariant.product_id == Product.id)
      .where(
        Product.archived.is_(False),
        ProductVariant.archived.is_(False),
        ProductVariant.offer.has(Offer.is_active.is_(True)),
        k9_condition,
        *search_conditions,
      )
      .distinct()
      .order_by(Product.category_id)
    )
    k9_category_ids = [str(value) for value in (await self.session.scalars(category_tree(k9_categories_query, ancestors=True))).all()]
    return {"available": available, "k9_category_ids": k9_category_ids}

  @staticmethod
  def _normalize_filter_values(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple, set)) else [value]
    normalized: list[str] = []
    for item in values:
      if item is None:
        continue
      normalized.extend(part.strip() for part in str(item).split(",") if part.strip())
    return list(dict.fromkeys(normalized))

  def _normalize_stock_filters(self, filters: dict[str, Any]) -> dict[str, list[Any]]:
    normalized: dict[str, list[Any]] = {}
    for name in ("category", *STOCK_ATTRIBUTE_NAMES):
      values = self._normalize_filter_values(filters.get(name))
      if name == "category":
        parsed_values = [int(value) for value in values if value.isdigit() and int(value) > 0]
        values = parsed_values or ([-1] if values else [])
      elif name == "fixation":
        values = [value.lower() for value in values]
      if values:
        normalized[name] = values
    return normalized

  @staticmethod
  def _attribute_condition(filter_name: str, values: list[Any]):
    attribute_name = STOCK_ATTRIBUTE_NAMES[filter_name]
    value_condition = (
      func.lower(AttributeOption.value).in_(values)
      if filter_name == "fixation"
      else AttributeOption.value.in_(values)
    )
    # An indexed set of variant IDs avoids three nested correlated EXISTS
    # for every candidate variant and every facet query.
    return ProductVariant.id.in_(
      select(ProductAttribute.variant_id)
      .join(AttributeOption, AttributeOption.id == ProductAttribute.option_id)
      .join(Attribute, Attribute.id == AttributeOption.attribute_id)
      .where(Attribute.name == attribute_name, value_condition)
    )

  def _stock_variant_condition(
    self,
    filters: dict[str, list[Any]],
    excluded: set[str] | None = None,
  ):
    excluded = excluded or set()
    conditions = [
      ProductVariant.archived.is_(False),
      ProductVariant.offer.has(Offer.is_active.is_(True)),
    ]
    for filter_name in STOCK_ATTRIBUTE_NAMES:
      if filter_name in excluded or not filters.get(filter_name):
        continue
      conditions.append(self._attribute_condition(filter_name, filters[filter_name]))
    return and_(*conditions)
  
  async def _get_attrs(self, **filters) -> dict[str, Any]:
    # Metadata must never traverse categories -> products or options -> variants.
    attributes = (await self.session.scalars(
      select(Attribute).options(raiseload("*"), selectinload(Attribute.options))
    )).all()
    categories = await self.session.execute(
      select(
        Category,
        ~Category.products.any() & ~Category.children.any(),
        Category.id.in_(category_tree(select(Product.category_id).where(Product.archived.is_(False)), ancestors=True)),
      ).options(raiseload("*"))
    )
    return dict(
      attributes=[attribute.json for attribute in attributes],
      categories=[
        dict(category.json, has_unarchived_products=has_unarchived,
          is_legacy_root=category.parent_id is None and category.source_path_key is None,
          **({"empty": True} if empty else {}))
        for category, empty, has_unarchived in categories
      ],
    )

  async def _discounts(self, products: list[Product] | None = None) -> dict:
    query = (
      select(Discount, DiscountProduct.entity_type, DiscountProduct.entity_uuid)
      .outerjoin(DiscountProduct, DiscountProduct.discount_id == Discount.id)
      .where(Discount.active.is_(True), Discount.amount > 0)
      .order_by(Discount.id)
    )
    if products is not None:
      # Keep parameter counts bounded for full admin exports.
      if len(products) + sum(len(p.variants) for p in products) <= 500:
        variants = [v.uuid for p in products for v in p.variants]
        query = query.where(or_(
          Discount.all_products.is_(True),
          and_(DiscountProduct.entity_type == "product", DiscountProduct.entity_uuid.in_([p.uuid for p in products])),
          and_(DiscountProduct.entity_type == "variant", DiscountProduct.entity_uuid.in_(variants)),
        ))
    rules = {}
    for discount, entity_type, entity_uuid in await self.session.execute(query):
      key = None if discount.all_products else (entity_type, entity_uuid)
      rules.setdefault(key, {})[discount.id] = {
        "uuid": discount.uuid,
        "name": discount.name,
        "percent": format(discount.amount.normalize(), "f"),
      }
    return rules

  @staticmethod
  def applicable_discounts(discounts: dict, product_uuid, variant_uuid) -> list[dict]:
    return list((
      discounts.get(None, {})
      | discounts.get(("product", product_uuid), {})
      | discounts.get(("variant", variant_uuid), {})
    ).values())

  async def _response(
    self,
    products: list[Product],
    page: int,
    page_size: int,
    public: bool,
    total_items: int | None = None,
    total_pages: int | None = None,
    has_next_page: bool = False,
  ) -> dict[str, Any]:
    discounts = await self._discounts(products) if products else {}
    items = [
      item for product in products
      if (item := self._serialize(product, public, discounts)) is not None
    ]
    response = {
      "items": items,
      "page_index": page,
      "page_size": page_size,
      "has_next_page": has_next_page,
    }
    if total_items is not None:
      response["total_items"] = total_items
    if total_pages is not None:
      response["total_pages"] = total_pages
    return response

  def _serialize(self, product: Product, public: bool, discounts: dict) -> dict[str, Any] | None:
    variants = sorted(
      product.variants,
      key=lambda variant: (variant.archived, variant.name.lower(), variant.id),
    )
    if public:
      variants = [
        variant
        for variant in variants
        if not variant.archived and variant.offer is not None and variant.offer.is_active
      ]
      variants.sort(key=lambda variant: min((
        link.option.value_sort_key for link in variant.attributes
        if link.option.attribute.name == STOCK_ATTRIBUTE_NAMES["color"]
      ), default=b'1'))
      if not variants:
        return None

    item = product.base_json
    item["variants"] = [
      variant.json | {
        "image_url": (
          f"{settings.S3_DOMAIN.rstrip('/')}/{variant.image_key.lstrip('/')}"
          if variant.image_key else None
        ),
      }
      for variant in variants
    ]
    item["variants_count"] = sum(v.offer.quantity for v in variants)
    for variant, variant_item in zip(variants, item["variants"]):
      applicable = []
      if not product.archived and not variant.archived and variant.offer.is_active:
        applicable = self.applicable_discounts(discounts, product.uuid, variant.uuid)
      variant_item["offer"]["discounts"] = applicable
    item["has_discounts"] = any(variant["offer"]["discounts"] for variant in item["variants"])
    first_variant_key = next(
      (variant.image_key for variant in variants if variant.image_key),
      None,
    )
    item["images"] = ([{
      "object_key": first_variant_key,
      "url": f"{settings.S3_DOMAIN.rstrip('/')}/{first_variant_key.lstrip('/')}",
      "primary": True,
    }] if first_variant_key else [])
    if public:
      item["min_price"] = min(variant.offer.amount for variant in variants)
    return item

  def _page_limit(self) -> int:
    value = self.server_settings.get(SettingsKeys.PRODUCTS_PAGE_LIMIT, DEFAULT_PAGE_LIMIT)
    if isinstance(value, bool):
      return DEFAULT_PAGE_LIMIT
    try:
      return max(1, min(int(value), MAX_PAGE_LIMIT))
    except (TypeError, ValueError):
      return DEFAULT_PAGE_LIMIT

  def _pagination(self, page: int, page_size: int | None = None) -> int:
    if page < 0:
      raise ValueError("Page must be greater than or equal to zero")
    if page_size is None:
      return self._page_limit()
    return max(1, min(page_size, MAX_PAGE_LIMIT))
