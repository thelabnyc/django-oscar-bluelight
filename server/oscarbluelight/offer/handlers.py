from datetime import datetime, timedelta
from functools import partial
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_migrate, post_save
from django.dispatch import receiver
from django.utils import timezone
from oscar.core.loading import get_model

from . import tasks
from .applicator import pricing_cache_ns
from .groups import ensure_all_system_groups_exist
from .models import (
    Benefit,
    Condition,
    ConditionalOffer,
    OfferGroup,
    Range,
    RangeProduct,
)

Category = get_model("catalogue", "Category")
ProductCategory = get_model("catalogue", "ProductCategory")
Product = get_model("catalogue", "Product")
ProductClass = get_model("catalogue", "ProductClass")
StockRecord = get_model("partner", "StockRecord")
Order = get_model("order", "Order")
OrderDiscount = get_model("order", "OrderDiscount")


# Invalidate cosmetic price cache whenever any Offer or StockRecord data changes
@receiver(post_save, sender=OfferGroup)
@receiver(post_save, sender=ConditionalOffer)
@receiver(post_save, sender=Benefit)
@receiver(post_save, sender=Condition)
@receiver(post_save, sender=StockRecord)
def invalidate_pricing_cache_ns(
    sender: (type[OfferGroup | ConditionalOffer | Benefit | Condition | StockRecord]),
    instance: OfferGroup | ConditionalOffer | Benefit | Condition | StockRecord,
    **kwargs: Any,
) -> None:
    transaction.on_commit(lambda: pricing_cache_ns.invalidate())


# Whenever anything changes that might affect the range membership data, queue
# a refresh of the materialized view. Once the MV refresh is done, the task will
# also invalidate pricing_cache_ns
@receiver(post_save, sender=Category)
@receiver(post_save, sender=ProductCategory)
@receiver(post_save, sender=Product)
@receiver(post_save, sender=ProductClass)
@receiver(post_save, sender=Range)
@receiver(post_save, sender=RangeProduct)
@receiver(m2m_changed, sender=Range.included_products.through)
@receiver(m2m_changed, sender=Range.excluded_products.through)
@receiver(m2m_changed, sender=Range.classes.through)
@receiver(m2m_changed, sender=Range.included_categories.through)
@receiver(m2m_changed, sender=Range.excluded_categories.through)
def queue_rps_view_refresh(*args: Any, **kwargs: Any) -> None:
    def _queue() -> None:
        now = datetime.timestamp(timezone.now())
        tasks.refresh_rps_view.enqueue(now)

    transaction.on_commit(_queue)


# Create system groups post-migration
@receiver(post_migrate)
def post_migrate_ensure_all_system_groups_exist(
    sender: Any,
    **kwargs: Any,
) -> None:
    ensure_all_system_groups_exist()


# Whenever an Order is created/changed or an OrderDiscount is created, changed,
# or deleted, queue a task to recalculate the Offer application totals. Run this
# update task in the background since it has the potential to be a little slow,
# and it should be fine if the stats/usage data is a few seconds behind.
#
# Trade-off: connecting post_delete on OrderDiscount disables Django's Collector
# fast-delete for OrderDiscount rows and schedules one on_commit enqueue per
# deleted row (matching post_save). Redundant executions are skipped in the
# worker via ViewRefreshLog.is_refresh_needed; if bulk order purges ever become
# common, coalesce enqueues per transaction.
@receiver(post_save, sender=Order)
@receiver(post_save, sender=OrderDiscount)
@receiver(post_delete, sender=OrderDiscount)
def queue_recalculate_offer_application_totals(
    sender: type[Order | OrderDiscount],
    **kwargs: Any,
) -> None:
    now = timezone.now()
    delay: timedelta = getattr(
        settings,
        "BLUELIGHT_OFFER_RECALC_DELAY",
        timedelta(minutes=5),
    )
    task = tasks.recalculate_offer_application_totals
    if delay:
        task = task.using(run_after=now + delay)
    transaction.on_commit(partial(task.enqueue, datetime.timestamp(now)))
