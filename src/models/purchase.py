import enum
import uuid
from decimal import Decimal

from sqlalchemy import Enum, ForeignKey, Integer, JSON, Numeric, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship
from uuid import UUID

from .base import Base


class PurchaseStatus(enum.Enum):
  CREATED = "created"
  AWAITING_PAYMENT = "awaiting_payment"
  PROCESSING = "processing"
  ASSEMBLING = "assembling"
  DELIVERING = "delivering"
  FINISHED = "finished"


class Purchase(Base):
  id: Mapped[int] = mapped_column(Integer, primary_key=True)
  uuid: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, index=True, default=lambda: str(uuid.uuid4()))
  payment_id: Mapped[int | None] = mapped_column(ForeignKey("payments.id"), nullable=True, index=True)
  product_ids: Mapped[list[int]] = mapped_column(JSON, nullable=False)
  properties: Mapped[dict[str, list[str]]] = mapped_column(JSON, nullable=False, default=dict)
  product_quantities: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False, default=dict)
  quantity: Mapped[int] = mapped_column(Integer, nullable=False)
  contact_info: Mapped[dict] = mapped_column(JSON, nullable=False)
  comment: Mapped[str | None] = mapped_column(Text, nullable=True)
  delivery: Mapped[dict | None] = mapped_column(JSON, nullable=True)
  final_price: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
  price_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
  status: Mapped[PurchaseStatus] = mapped_column(
    Enum(PurchaseStatus),
    nullable=False,
    default=PurchaseStatus.CREATED,
    server_default=PurchaseStatus.CREATED.name,
  )
  payment: Mapped["Payment | None"] = relationship("Payment", lazy="selectin") # type: ignore

  def __init__(
    self,
    product_ids: list[int],
    properties: dict[str, list[str]],
    product_quantities: dict[str, int],
    quantity: int,
    contact_info: dict,
    final_price: Decimal,
    payment_id: int | None = None,
    purchase_uuid: str | None = None,
    status: PurchaseStatus | str = PurchaseStatus.CREATED,
    delivery: dict | None = None,
    comment: str | None = None,
    **kwargs,
  ) -> None:
    self.uuid = purchase_uuid or str(uuid.uuid4())
    self.payment_id = payment_id
    self.product_ids = product_ids
    self.properties = properties
    self.product_quantities = product_quantities
    self.quantity = quantity
    self.contact_info = contact_info
    self.comment = (comment or '').strip() or None
    self.delivery = delivery
    self.final_price = final_price
    self.status = self._coerce_status(status)

  @staticmethod
  def _coerce_status(status: PurchaseStatus | str) -> PurchaseStatus:
    if isinstance(status, PurchaseStatus):
      return status
    return PurchaseStatus(status)

  @property
  def json(self) -> dict:
    return dict(
      id=self.id, uuid=self.uuid, payment_id=self.payment_id, product_ids=self.product_ids,
      properties=self.properties, product_quantities=self.product_quantities,
      quantity=self.quantity, contact_info=self.contact_info, delivery=self.delivery, final_price=self.final_price,
      status=self.status.value, created_ts=self.created_ts, updated_ts=self.updated_ts
    )


class PurchaseSubmission(Base):
  id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
  uuid: Mapped[UUID] = mapped_column(Uuid, nullable=False, unique=True)
  warehouse_state: Mapped[str | None] = mapped_column(String(255), nullable=True)
  order_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
  purchase_id: Mapped[int] = mapped_column(Integer, ForeignKey('purchases.id'), nullable=False, unique=True)

  @property
  def json(self):
    return dict(id=self.id, uuid=self.uuid, order_id=self.order_id)
