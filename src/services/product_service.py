from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload, selectinload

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
    options = (await session.execute(select(AttributeOption).where(AttributeOption.id.in_(ids)))).scalars().all()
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
      .options(
        raiseload("*"),
        selectinload(Product.category),
        selectinload(Product.variants)
          .selectinload(ProductVariant.attributes)
          .selectinload(ProductAttribute.option)
          .selectinload(AttributeOption.attribute),
        selectinload(Product.variants).selectinload(ProductVariant.offer),
      )
    )
    query = self._apply_product_sort(query, sort_by, sort_direction)
    if limit is not None:
      query = query.offset(page * limit).limit(limit + 1)
    products = (await self.session.execute(query)).scalars().all()
    return await self._response(
      products,
      page,
      limit,
      public=False,
      page_size=resolved_page_size,
      total_items=total_items,
      total_pages=total_pages,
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
  
  async def _get_product(self, id: int) -> dict:
    product = await Product.first(
      self.session,
      id=id,
      relationships=["category", "variants.attributes.option.attribute", "variants.offer"],
    )
    if not product: raise JSRError('not_found', message=f'Product[{id}] is not found!')
    item = self._serialize(product, True, await self._discounts())
    if item is None:
      raise JSRError('not_found', message=f'Product[{id}] is not available!')
    return item

  async def _get_stock(self, page: int, page_size: int | None = None, search: str | None = None, **filters) -> dict[str, Any]:
    limit = self._pagination(page, page_size)
    normalized_filters = self._normalize_stock_filters(filters)
    variant_condition = self._stock_variant_condition(normalized_filters)
    color_keys = (
      select(ProductVariant.product_id, func.min(AttributeOption.value_sort_key).label("color_key"))
      .join(ProductAttribute, ProductAttribute.variant_id == ProductVariant.id)
      .join(AttributeOption, AttributeOption.id == ProductAttribute.option_id)
      .join(Attribute, Attribute.id == AttributeOption.attribute_id)
      .where(Attribute.name == STOCK_ATTRIBUTE_NAMES["color"], variant_condition)
      .group_by(ProductVariant.product_id)
      .subquery()
    )

    query = (
      select(Product)
      .where(
        Product.archived.is_(False),
        Product.variants.any(variant_condition),
        *self._product_search_conditions(search),
      )
      .outerjoin(color_keys, color_keys.c.product_id == Product.id)
      .order_by(func.coalesce(color_keys.c.color_key, b'1'), Product.name, Product.id)
      .offset(page * limit)
      .limit(limit + 1)
      .options(
        raiseload("*"),
        selectinload(Product.category),
        selectinload(Product.variants.and_(variant_condition))
          .selectinload(ProductVariant.attributes)
          .selectinload(ProductAttribute.option)
          .selectinload(AttributeOption.attribute),
        selectinload(Product.variants.and_(variant_condition))
          .selectinload(ProductVariant.offer),
      )
      .execution_options(populate_existing=True)
    )
    categories = normalized_filters.get("category", [])
    if categories:
      query = query.where(Product.category_id.in_(category_tree(categories)))

    products = (await self.session.execute(query)).scalars().all()
    return await self._response(products, page, limit, public=True, page_size=limit)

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

  async def _discounts(self) -> dict:
    query = (
      select(Discount, DiscountProduct.entity_type, DiscountProduct.entity_uuid)
      .outerjoin(DiscountProduct, DiscountProduct.discount_id == Discount.id)
      .where(Discount.active.is_(True), Discount.amount > 0)
      .order_by(Discount.id)
    )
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
    limit: int | None,
    public: bool,
    page_size: int | None = None,
    total_items: int | None = None,
    total_pages: int | None = None,
  ) -> dict[str, Any]:
    page_products = products if limit is None else products[:limit]
    discounts = await self._discounts() if page_products else {}
    items = [
      item for product in page_products
      if (item := self._serialize(product, public, discounts)) is not None
    ]
    response = {
      "items": items,
      "page_index": page,
      "page_size": page_size or limit or self._page_limit(),
      "has_next_page": limit is not None and len(products) > limit,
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
