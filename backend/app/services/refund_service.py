"""按实际退款日期统一读取两种退款。负数只用于区分只读视图里的部分退款编号。"""
from sqlalchemy import select, union_all
from sqlalchemy.orm import aliased

from app.models.entities import PaymentRefund, UndeliveredRefund


_fields = [column.name for column in PaymentRefund.__table__.columns if column.name != "id"]
_events = union_all(
    select(PaymentRefund.id, *(getattr(PaymentRefund, key) for key in _fields)),
    select((-UndeliveredRefund.id).label("id"), *(getattr(UndeliveredRefund, key) for key in _fields)),
).subquery()
RefundEvent = aliased(PaymentRefund, _events, adapt_on_names=True)
