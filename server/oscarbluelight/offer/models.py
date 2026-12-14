from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, TypedDict
import copy
import logging
import math
import operator
import time

from django.conf import settings
from django.core import exceptions
from django.db import IntegrityError, connection, models
from django.db.models import F, Q, QuerySet
from django.db.models.base import ModelBase
from django.utils import timezone
from django.utils.encoding import force_str
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from oscar.apps.offer.abstract_models import (
    AbstractBenefit,
    AbstractCondition,
    AbstractConditionalOffer,
    AbstractRange,
    AbstractRangeProduct,
    AbstractRangeProductFileUpload,
)
from oscar.apps.offer.results import ApplicationResult
from oscar.apps.offer.utils import load_proxy, unit_price
from oscar.core.loading import get_class, get_model
from oscar.models.fields import AutoSlugField
from oscar.templatetags.currency_filters import currency
from thelabdb.pgviews import view as pg

from .results import (
    SHIPPING_DISCOUNT,
    ZERO_DISCOUNT,
    BasketDiscount,
    PostOrderAction,
    ShippingDiscount,
)
from .sql import SQL_RANGE_PRODUCTS, get_recalculate_offer_application_totals_sql
from .utils import get_line_filter_strategy

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise
    from oscar.apps.basket.models import Basket, Line
    from oscar.apps.catalogue.models import Product
    from oscar.apps.offer.results import OfferApplication as _OscarOfferApplication
    from oscar.apps.order.models import Order as _Order
    from oscar.apps.order.models import OrderDiscount as _OrderDiscount

    from ..mixins import BluelightBasketLineMixin as BasketLine
    from ..voucher.models import Voucher as _Voucher
    from .types import LinesTuple
    from .upsells import OfferUpsell

ExpandDownwardsCategoryQueryset = get_class(
    "catalogue.expressions", "ExpandDownwardsCategoryQueryset"
)

logger = logging.getLogger(__name__)


@dataclass
class OfferApplicationMemo:
    active: bool = True
    range_membership: dict[tuple[int, int], bool] = field(default_factory=dict)
    compound_children: dict[int, list[Condition]] = field(default_factory=dict)


_offer_application_memo: ContextVar[OfferApplicationMemo | None] = ContextVar(
    "oscarbluelight_offer_application_memo", default=None
)


def current_offer_application_memo() -> OfferApplicationMemo | None:
    memo = _offer_application_memo.get()
    return memo if memo is not None and memo.active else None


@contextmanager
def memoize_offer_application() -> Iterator[None]:
    """
    Remember range membership and compound condition children until the block exits.

    Offer application asks the same questions many times, and each answer
    costs a query. Keep the scope to one offer application, so edits made in
    the dashboard show up on the next one. Proxy ranges are left out because
    their answer may depend on more than the range and the product. Contexts
    copied inside the block
    (e.g. by asyncio tasks) keep a reference to the memo, so it is switched
    off on exit rather than only unset.
    """
    memo = OfferApplicationMemo()
    token = _offer_application_memo.set(memo)
    try:
        yield
    finally:
        memo.active = False
        _offer_application_memo.reset(token)


def _init_proxy_class[T: models.Model](obj: T, Klass: type) -> T:
    # Check if we're already the correct class
    if obj.__class__ == Klass:
        return obj

    # Check if we're using multi-table inheritance
    model_name = Klass._meta.model_name  # type: ignore[attr-defined]  # Django _meta API not fully typed
    if model_name and hasattr(obj, model_name):
        return getattr(obj, model_name)

    # A non-proxy (MTI) class needs its own child row. If one doesn't exist the
    # row is orphaned (e.g. corrupted before the save() auto-create was fixed);
    # class-swapping onto the concrete class here would 500 on any pk access, so
    # leave the instance as its base class instead.
    if not Klass._meta.proxy:  # type: ignore[attr-defined]  # Django _meta API not fully typed
        logger.warning(
            "%s %s has proxy_class %s but no child row; leaving as base",
            obj._meta.model_name,
            obj.pk,
            Klass.__name__,
        )
        return obj

    # Else, it's just a proxy model
    proxy = copy.deepcopy(obj)
    proxy.__class__ = Klass
    return proxy


class AvailabilityRestriction(TypedDict):
    description: str
    is_satisfied: bool


class OfferGroup(models.Model):
    """
    Ordered group of Offers
    """

    name = models.CharField(max_length=64, null=False)
    slug = AutoSlugField(populate_from="name", unique=True, null=True, overwrite=True)
    priority = models.IntegerField(null=False, unique=True)
    is_system_group = models.BooleanField(default=False, editable=False)

    class Meta:
        verbose_name = _("OfferGroup")
        ordering = ("-priority",)

    def __str__(self) -> str:
        return f"{self.name} (priority {self.priority})"


class ConditionalOffer(AbstractConditionalOffer):
    """
    groups  -- user groups
    offer_group -- FK to OfferGroup
    offerGroupA => [ o1, v2, o3 ], priority 1
    offerGroupB => [ o4, v3 ], priority 2
    To consume offers, loop through offers in offer group based on priority
    to consume OfferGroup -> only move to next (greater priority val) when previous
    offerGroup is consumed
    """

    short_name = models.CharField(
        _("Short Name"), max_length=50, help_text=_("Abbreviated version of offer name")
    )
    desktop_image = models.ImageField(
        _("Ad Image (Desktop)"),
        null=True,
        blank=True,
        upload_to=settings.BLUELIGHT_OFFER_IMAGE_FOLDER,
        help_text=_("Desktop image used for promo display."),
    )
    mobile_image = models.ImageField(
        _("Ad Image (Mobile)"),
        null=True,
        blank=True,
        upload_to=settings.BLUELIGHT_OFFER_IMAGE_FOLDER,
        help_text=_("Mobile image used for promo display."),
    )
    # When offer_type == "User", we use groups to determine which users get the offer
    groups = models.ManyToManyField(
        "auth.Group",
        verbose_name=_("User Groups"),
        blank=True,
        help_text=_(
            "Select which User Groups are eligible for this offer. If none are selected, all "
            "users are eligible."
        ),
    )
    offer_group = models.ForeignKey(
        OfferGroup,
        verbose_name=_("Offer Group"),
        related_name="offers",
        null=True,
        on_delete=models.CASCADE,
        help_text=_(
            "Select the Offer Group that this offer belongs to. Offer Group controls the order "
            "offers are applied in and which offers may be combined together."
        ),
    )
    affects_cosmetic_pricing = models.BooleanField(
        _("Affects Cosmetic Pricing?"),
        default=True,
        help_text=_(
            "Controls whether or not this offer will affect advertised product prices. Turn off "
            "for offers which should only apply once the product is in a customer's basket."
        ),
    )

    _condition_satisfying_lines: list[Line] | None = None

    class Meta:
        ordering = ("-offer_group__priority", "-priority", "pk")

    @classmethod
    def recalculate_offer_application_totals(cls) -> None:
        Order: type[_Order] = get_model("order", "Order")
        OrderDiscount: type[_OrderDiscount] = get_model("order", "OrderDiscount")
        start_ns = time.perf_counter_ns()
        update_sql = get_recalculate_offer_application_totals_sql(
            Order=Order,
            OrderDiscount=OrderDiscount,
            ConditionalOffer=cls,
            ignored_order_statuses=settings.BLUELIGHT_IGNORED_ORDER_STATUSES,
        )
        with connection.cursor() as cursor:
            cursor.execute(update_sql)
            updated_rows = cursor.rowcount
        end_ns = time.perf_counter_ns()
        elasped_ms = (end_ns - start_ns) / 1_000_000
        logger.info(
            "Successfully recalculated offer application totals in %.3fms. Updated %d offers.",
            elasped_ms,
            updated_rows,
        )

    def availability_restrictions(self) -> list[AvailabilityRestriction]:
        restrictions: list[AvailabilityRestriction] = (
            super().availability_restrictions()
        )
        if self.offer_type == self.USER:
            restrictions.append(
                {
                    "description": _("Offer is limited to user groups: %s")
                    % ", ".join(g.name for g in self.groups.all()),
                    "is_satisfied": True,
                }
            )
        return restrictions

    def get_upsell_details(self, basket: Basket) -> OfferUpsell | None:
        condition = self.condition.proxy()
        if isinstance(condition, Condition):
            return condition.get_upsell_details(self, basket)
        return None

    def apply_benefit(self, basket: Basket) -> ApplicationResult:
        self.reset_condition_satisfying_lines()
        try:
            return super().apply_benefit(basket)
        except Exception:
            logger.exception("Failed to apply benefit for offer %s", self.pk)
            return ZERO_DISCOUNT

    def record_usage(self, discount: _OscarOfferApplication | dict[str, Any]) -> None:
        ConditionalOffer.objects.filter(pk=self.pk).update(
            num_applications=(F("num_applications") + discount["freq"]),
            total_discount=(F("total_discount") + discount["discount"]),
            num_orders=(F("num_orders") + 1),
        )

    record_usage.alters_data = True  # type:ignore[attr-defined]  # Django alters_data convention

    def reset_condition_satisfying_lines(self) -> None:
        self._condition_satisfying_lines = []

    def add_condition_satisfying_lines(self, lines: Sequence[Line]) -> None:
        """Set the list of basket lines that satisfied the offer's condition."""
        current: list[Line] = (
            list(self._condition_satisfying_lines)
            if self._condition_satisfying_lines is not None
            else []
        )
        current += [line for line in lines if line not in current]
        self._condition_satisfying_lines = current

    def get_condition_satisfying_lines(self) -> Sequence[Line]:
        """Get the list of basket lines that satisfied the offer's condition."""
        lines: Sequence[Line] = self._condition_satisfying_lines or []
        return lines


class Benefit(AbstractBenefit):
    # Use this field to provide an hard-cap on the discount amount than a benefit
    # can provide.
    max_discount = models.DecimalField(
        _("Max discount"),
        decimal_places=2,
        max_digits=12,
        null=True,
        blank=True,
        help_text=_(
            "If set, do not allow this benefit to provide a discount greater "
            "than this amount (for a particular basket application)."
        ),
    )

    def proxy(self) -> Benefit:
        if self.proxy_class:
            Klass = load_proxy(self.proxy_class)
            return _init_proxy_class(self, Klass)
        return super().proxy()

    @property
    def name(self) -> StrOrPromise:
        proxy_instance = self.proxy()
        # An orphaned compound row (proxy_class set but no child row) resolves
        # its proxy back to the base class; fall back to the type label rather
        # than letting the base name property raise and 500 the dashboard.
        if self.proxy_class and self.__class__ == proxy_instance.__class__:
            return force_str(self.type_name)
        return force_str(proxy_instance.name)

    @property
    def type_name(self) -> str:
        benefit_classes = getattr(settings, "BLUELIGHT_BENEFIT_CLASSES", [])
        names = dict(benefit_classes)
        names["oscarbluelight.offer.benefits.CompoundBenefit"] = _("Compound benefit")
        return names.get(self.proxy_class, self.proxy_class) or ""

    @property
    def non_voucher_offers(self) -> QuerySet[ConditionalOffer]:
        return self.offers.exclude(offer_type=ConditionalOffer.VOUCHER).all()

    @property
    def vouchers(self) -> list[_Voucher]:
        from ..voucher.models import Voucher

        vouchers: list[_Voucher] = []
        for offer in self.offers.filter(offer_type=ConditionalOffer.VOUCHER).all():
            vouchers.extend(Voucher.objects.filter(offers=offer, parent=None).all())
        return vouchers

    def clean(self) -> None:
        if self.type:
            raise exceptions.ValidationError(
                _("Benefit should not have a type field. Use proxy class instead.")
            )
        proxy_instance = self.proxy()
        cleaner = getattr(proxy_instance, "_clean", None)
        if cleaner and callable(cleaner):
            return cleaner()
        return super().clean()

    def save(
        self,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        ret = super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        # If the elected proxy_class isn't a proxy model, it has it's own table where a row needs to exist.
        if self.proxy_class:
            Klass = load_proxy(self.proxy_class)
            if (
                self.__class__ != Klass
                and not Klass._meta.proxy  # type: ignore[attr-defined]  # Django _meta API not fully typed
                and not Klass.objects.filter(pk=self.pk).exists()  # type: ignore[attr-defined]  # dynamic proxy class loaded at runtime
            ):
                child = Klass()
                for model_field in Klass._meta.concrete_fields:  # type: ignore[attr-defined]  # Django _meta API not fully typed
                    if hasattr(self, model_field.attname):
                        setattr(
                            child,
                            model_field.attname,
                            getattr(self, model_field.attname),
                        )
                setattr(child, Klass._meta.pk.attname, self.pk)  # type: ignore[attr-defined]  # Django _meta API not fully typed
                child.save()
        return ret

    def _get_max_discount_amount(
        self, max_total_discount: Decimal | None = None
    ) -> Decimal:
        if max_total_discount is not None:
            return max_total_discount
        if self.max_discount is not None:
            return self.max_discount
        return Decimal(math.inf)

    def _append_max_discount_to_text(self, text: StrOrPromise) -> StrOrPromise:
        if self.max_discount:
            text += _(", maximum discount of %(max_discount)s") % {
                "max_discount": currency(self.max_discount),
            }
        return text

    def get_applicable_lines(
        self,
        offer: ConditionalOffer,
        basket: Basket,
        range: Range | None = None,
    ) -> list[LinesTuple]:
        """
        Return the basket lines that are available to be discounted, with line filter strategy applied.

        This method first calls the parent implementation to get the base applicable lines,
        then applies the configured line filter strategy to potentially filter the results
        based on custom logic.
        """
        # Get the base applicable lines from parent implementation
        line_tuples = super().get_applicable_lines(offer, basket, range)
        # Apply line filter strategy
        strategy = get_line_filter_strategy()
        return strategy.filter_lines(offer, basket, line_tuples)


class Condition(AbstractCondition):
    _satisfying_lines: list[BasketLine] = []

    def proxy(self) -> Condition:
        if self.proxy_class:
            Klass = load_proxy(self.proxy_class)
            return _init_proxy_class(self, Klass)
        return super().proxy()

    @property
    def name(self) -> StrOrPromise:
        proxy_instance = self.proxy()
        # An orphaned compound row (proxy_class set but no child row) resolves
        # its proxy back to the base class; fall back to the type label rather
        # than letting the base name property raise and 500 the dashboard.
        if self.proxy_class and self.__class__ == proxy_instance.__class__:
            return force_str(self.type_name)
        return force_str(proxy_instance.name)

    @property
    def type_name(self) -> str:
        condition_classes = getattr(settings, "BLUELIGHT_CONDITION_CLASSES", [])
        names = dict(condition_classes)
        names["oscarbluelight.offer.conditions.CompoundCondition"] = _(
            "Compound condition"
        )
        return names.get(self.proxy_class, self.proxy_class)  # type: ignore[return-value]  # dict.get returns str|StrOrPromise but that matches return type

    @property
    def non_voucher_offers(self) -> QuerySet[ConditionalOffer]:
        return self.offers.exclude(offer_type=ConditionalOffer.VOUCHER).all()

    @property
    def vouchers(self) -> QuerySet[_Voucher]:
        from ..voucher.models import Voucher

        return (
            Voucher.objects.filter(
                offers__in=self.offers.filter(
                    offer_type=ConditionalOffer.VOUCHER
                ).all(),
                parent=None,
            )
            .distinct()
            .select_related()
        )

    def get_upsell_details(
        self,
        offer: ConditionalOffer,
        basket: Basket,
    ) -> OfferUpsell | None:
        return None

    def get_applicable_lines(
        self,
        offer: ConditionalOffer,
        basket: Basket,
        most_expensive_first: bool = True,
    ) -> list[LinesTuple]:
        """
        Return line data for the lines that can be consumed by this condition
        """
        line_tuples = []
        for line in basket.all_lines():
            if not self.can_apply_condition(line):
                continue
            price = unit_price(offer, line)
            if price is None:
                continue
            line_tuples.append((price, line))
        key = operator.itemgetter(0)
        if most_expensive_first:
            return sorted(line_tuples, reverse=True, key=key)
        return sorted(line_tuples, key=key)

    def clean(self) -> None:
        if self.type:
            raise exceptions.ValidationError(
                _("Condition should not have a type field. Use proxy class instead.")
            )
        proxy_instance = self.proxy()
        cleaner = getattr(proxy_instance, "_clean", None)
        if cleaner and callable(cleaner):
            return cleaner()

    def save(
        self,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        ret = super().save(
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        # If the elected proxy_class isn't a proxy model, it has it's own table where a row needs to exist.
        if self.proxy_class:
            Klass = load_proxy(self.proxy_class)
            if (
                self.__class__ != Klass
                and not Klass._meta.proxy  # type: ignore[attr-defined]  # Django _meta API not fully typed
                and not Klass.objects.filter(pk=self.pk).exists()  # type: ignore[attr-defined]  # dynamic proxy class loaded at runtime
            ):
                child = Klass()
                for model_field in Klass._meta.concrete_fields:  # type: ignore[attr-defined]  # Django _meta API not fully typed
                    if hasattr(self, model_field.attname):
                        setattr(
                            child,
                            model_field.attname,
                            getattr(self, model_field.attname),
                        )
                setattr(child, Klass._meta.pk.attname, self.pk)  # type: ignore[attr-defined]  # Django _meta API not fully typed
                child.save()
        return ret


class Range(AbstractRange):
    def contains_product(self, product: Product) -> bool:
        memo = current_offer_application_memo()
        if memo is None or self.proxy_class or self.pk is None or product.pk is None:
            return super().contains_product(product)
        key = (self.pk, product.pk)
        if key not in memo.range_membership:
            memo.range_membership[key] = super().contains_product(product)
        return memo.range_membership[key]

    @cached_property
    def product_queryset(self) -> QuerySet[Product]:
        Product = self.included_products.model
        # Use the "Include All" escape hatch?
        if self.includes_all_products:
            _filter = Q(id__in=self.excluded_products.values("id"))
            # extend filter if excluded_categories exist
            if self.excluded_categories.exists():
                expanded_range_categories = ExpandDownwardsCategoryQueryset(
                    self.excluded_categories.values("id")
                )
                _filter |= Q(categories__in=expanded_range_categories)
                # extend filter for parent categories, exclude parent = None
                if (
                    Product.objects.exclude(parent=None)
                    .filter(parent__categories__in=expanded_range_categories)
                    .exists()
                ):
                    _filter |= Q(parent__categories__in=expanded_range_categories)

            # Filter out blacklisted
            return Product.objects.exclude(_filter)
        # Query the cache view
        return Product.objects.all().filter(cached_ranges__range=self)

    @classmethod
    def contains_product_bulk(
        cls,
        product: Product,
        ranges: Iterable[Range],
    ) -> set[int]:
        """Check which of the given ranges contain the product, in bulk.

        Returns a set of Range primary keys that contain the product.
        Uses the RangeProductSet materialized view for standard ranges (single
        query), Oscar's RangeQuerySet for includes_all_products ranges (single
        query), and falls back to individual contains_product() calls only for
        proxy ranges whose logic can't be batched.
        """
        standard_range_ids: set[int] = set()
        all_products_range_ids: set[int] = set()
        proxy_ranges: list[Range] = []

        for rng in ranges:
            if rng.proxy_class:
                proxy_ranges.append(rng)
            elif rng.includes_all_products:
                all_products_range_ids.add(rng.pk)
            else:
                standard_range_ids.add(rng.pk)

        result: set[int] = set()

        # Batch 1: Standard ranges — single query against the materialized view
        if standard_range_ids:
            result.update(
                RangeProductSet.objects.filter(
                    product=product,
                    range_id__in=standard_range_ids,
                ).values_list("range_id", flat=True)
            )

        # Batch 2: includes_all_products ranges — single query via Oscar's
        # RangeQuerySet.contains_product() which handles exclusions
        if all_products_range_ids:
            result.update(
                cls.objects.filter(pk__in=all_products_range_ids)
                .contains_product(product)  # type: ignore[attr-defined]  # Oscar's RangeQuerySet method not in stubs
                .values_list("pk", flat=True)
            )

        # Batch 3: Proxy ranges — must call individually since proxy logic
        # is arbitrary Python code
        for rng in proxy_ranges:
            if rng.contains_product(product):
                result.add(rng.pk)

        return result

    def all_products_consistent(self) -> QuerySet[Product]:
        """
        Get the list of products without using the materialized view.
        oscar.apps.offer.abstract_models.AbstractRange.product_queryset
        without utilizing @cached_property
        """
        return AbstractRange.product_queryset.real_func(  # type:ignore[attr-defined]  # accessing cached_property internals
            self
        )

    def add_product_batch(self, products: Collection[Product]) -> None:
        """
        Same as Range.add_product, but works on a batch of products (in order to optimize the number
        of queries run on the DB)
        """
        from .handlers import queue_rps_view_refresh

        # Insert new rows into the included_products relationship
        RangeProduct = self.included_products.through
        rows = [RangeProduct(range=self, product=product) for product in products]  # type: ignore[misc]  # m2m through model constructor
        RangeProduct.objects.bulk_create(rows, ignore_conflicts=True)
        # Remove product from excluded products if it was removed earlier and
        # re-added again, thus it returns back to the range product list.
        ExcludedProduct = self.excluded_products.through
        ExcludedProduct.objects.filter(  # type: ignore[misc]  # m2m through model manager
            range=self,
            product__in=products,
        ).all().delete()
        # Queue a view refresh
        queue_rps_view_refresh()
        # Invalidate cache because queryset has changed
        self.invalidate_cached_queryset()

    def exclude_product_batch(self, products: Collection[Product]) -> None:
        """
        Inverse of add_product_batch
        """
        from .handlers import queue_rps_view_refresh

        # Insert new rows into the excluded_products relationship
        ExcludedProduct = self.excluded_products.through
        rows = [ExcludedProduct(range=self, product=product) for product in products]  # type: ignore[misc]  # m2m through model constructor
        ExcludedProduct.objects.bulk_create(
            rows,
            ignore_conflicts=True,
        )
        # Remove product from excluded products if it was removed earlier and
        # re-added again, thus it returns back to the range product list.
        RangeProduct = self.included_products.through
        RangeProduct.objects.filter(range=self, product__in=products).all().delete()  # type: ignore[misc]  # m2m through model manager
        # Queue a view refresh
        queue_rps_view_refresh()
        # Invalidate cache because queryset has changed
        self.invalidate_cached_queryset()

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        # Disallow deleting a range with any dependents
        if self.benefit_set.exists() or self.condition_set.exists():
            raise IntegrityError(
                _("Can not delete range with a dependent benefit or condition.")
            )
        return super().delete(*args, **kwargs)


class RangeProduct(AbstractRangeProduct):
    pass


class RangeProductFileUpload(AbstractRangeProductFileUpload):
    pass


class RangeProductSet(pg.MaterializedView):
    range = models.ForeignKey(
        Range, related_name="cached_products", on_delete=models.DO_NOTHING
    )
    product = models.ForeignKey(
        "catalogue.Product", related_name="cached_ranges", on_delete=models.DO_NOTHING
    )

    concurrent_index = "range_id, product_id"
    sql = SQL_RANGE_PRODUCTS

    class Meta:
        managed = False


class ViewRefreshLog(models.Model):
    class ViewType(models.IntegerChoices):
        RANGE_PRODUCT_SET = 1, _("Range Product Set")
        OFFER_APPLICATION_TOTALS = 2, _("Offer Application Totals")

    view_type = models.PositiveSmallIntegerField(choices=ViewType.choices)
    refreshed_on = models.DateTimeField()

    class Meta:
        ordering = ("-refreshed_on", "view_type")
        indexes = [
            models.Index(fields=["view_type", "refreshed_on"]),
        ]

    @classmethod
    def log_view_refresh(cls, view_type: ViewType) -> None:
        now = timezone.now()
        # Truncate old log entries
        threshold = now - timedelta(hours=1)
        cls.objects.filter(
            view_type=view_type,
            refreshed_on__lte=threshold,
        ).all().delete()
        # Log the refresh
        cls.objects.create(view_type=view_type, refreshed_on=now)

    @classmethod
    def is_refresh_needed(cls, view_type: ViewType, requested_on_dt: datetime) -> bool:
        if timezone.is_naive(requested_on_dt):
            requested_on_dt = timezone.make_aware(requested_on_dt)
        last_refresh_dt = cls.get_last_refresh_dt(view_type)
        if last_refresh_dt is None:
            return True
        if timezone.is_naive(last_refresh_dt):
            last_refresh_dt = timezone.make_aware(last_refresh_dt)
        logger.info(
            "Evaluating RangeProductSetRefreshLog.is_refresh_needed. RequestedOn:[%s], LastRefresh:[%s]",
            requested_on_dt,
            last_refresh_dt,
        )
        return requested_on_dt >= last_refresh_dt

    @classmethod
    def get_last_refresh_dt(cls, view_type: ViewType) -> datetime | None:
        entry = cls.objects.filter(view_type=view_type).first()
        if not entry:
            return None
        return entry.refreshed_on


# Make proxy_class field not unique.
Condition._meta.get_field("proxy_class")._unique = False  # type:ignore[attr-defined]  # Django _meta internals; required to allow non-unique proxy_class


__all__: list[str] = [
    "SHIPPING_DISCOUNT",
    "ZERO_DISCOUNT",
    "BasketDiscount",
    "Benefit",
    "Condition",
    "ConditionalOffer",
    "OfferGroup",
    "PostOrderAction",
    "Range",
    "RangeProduct",
    "RangeProductFileUpload",
    "ShippingDiscount",
]


from .benefits import *
from .benefits import __all__ as benefit_classes
from .conditions import *
from .conditions import __all__ as condition_classes

__all__.extend(benefit_classes)
__all__.extend(condition_classes)
