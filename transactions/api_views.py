from decimal import Decimal

from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.models import FarmMembership, Profile
from transactions import services
from transactions.models import (
    LivestockClass,
    LivestockKind,
    PaymentMethod,
    PaymentMode,
)


def _get_farm_for_user(user):
    if not user or not user.is_authenticated:
        return None

    try:
        profile = Profile.objects.select_related("farm").get(user=user, is_active=True)
        if profile.farm and profile.farm.is_active:
            return profile.farm
    except Profile.DoesNotExist:
        pass

    membership = (
        FarmMembership.objects
        .select_related("farm")
        .filter(user=user, is_active=True, farm__is_active=True)
        .order_by("id")
        .first()
    )
    if membership:
        return membership.farm

    return None


def _decimal_payload(value):
    return str(Decimal(value or 0).quantize(Decimal("0.01")))


def _stock_payload_for_farm(farm):
    stock_map = services.stock_map(farm)
    kind_labels = dict(LivestockKind.choices)
    class_labels = dict(LivestockClass.choices)

    items = []
    by_kind = {}

    for (kind, livestock_class), qty in sorted(stock_map.items()):
        if qty == 0:
            continue

        by_kind.setdefault(
            kind,
            {
                "kind": kind,
                "kind_label": str(kind_labels.get(kind, kind)),
                "total": Decimal("0"),
                "classes": {},
            },
        )

        by_kind[kind]["total"] += qty
        by_kind[kind]["classes"][livestock_class] = qty

        items.append(
            {
                "kind": kind,
                "kind_label": str(kind_labels.get(kind, kind)),
                "livestock_class": livestock_class,
                "class_label": str(class_labels.get(livestock_class, livestock_class)),
                "quantity": _decimal_payload(qty),
            }
        )

    by_kind_payload = []
    for kind, data in sorted(by_kind.items()):
        by_kind_payload.append(
            {
                "kind": kind,
                "kind_label": data["kind_label"],
                "total": _decimal_payload(data["total"]),
                "classes": [
                    {
                        "livestock_class": livestock_class,
                        "class_label": str(class_labels.get(livestock_class, livestock_class)),
                        "quantity": _decimal_payload(qty),
                    }
                    for livestock_class, qty in sorted(data["classes"].items())
                ],
            }
        )

    return {
        "items": items,
        "by_kind": by_kind_payload,
    }


def _transaction_payload(tx):
    return {
        "id": tx.id,
        "reference": tx.reference,
        "date": str(tx.date),
        "total_amount": _decimal_payload(tx.total_amount),
        "amount_paid": _decimal_payload(tx.amount_paid),
        "amount_due": _decimal_payload(tx.amount_due),
    }


def _line_payload(line):
    if not line:
        return {
            "kind": "",
            "livestock_class": "",
            "quantity": "0.00",
            "unit_price": "0.00",
            "amount": "0.00",
        }

    return {
        "kind": line.livestock_kind,
        "livestock_class": line.livestock_class,
        "quantity": _decimal_payload(line.quantity),
        "unit_price": _decimal_payload(line.unit_price),
        "amount": _decimal_payload(line.amount),
    }


def _transaction_response(tx, *, idempotent):
    line = tx.lines.first()

    return {
        "ok": True,
        "transaction": _transaction_payload(tx),
        "line": _line_payload(line),
        "idempotent": idempotent,
    }


def _error(err: services.ServiceError):
    # error: رمز ثابت يعتمد عليه تطبيق الجوال، message: نص عربي للمستخدم
    body = {"ok": False, "error": err.code, "message": err.message, **err.extra}
    return Response(body, status=err.status)


def _payload(request):
    """جسم الطلب يجب أن يكون كائنًا (JSON object أو form)، وإلا 400."""
    data = request.data
    if hasattr(data, "get"):
        return data, None
    return None, Response(
        {"ok": False, "error": "invalid_json", "message": "بيانات الطلب غير صالحة."},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _guard(request, perm):
    if not request.user.has_perm(perm):
        return None, Response(
            {"ok": False, "error": "permission denied", "message": "ليس لديك صلاحية لهذه العملية."},
            status=status.HTTP_403_FORBIDDEN,
        )

    farm = _get_farm_for_user(request.user)
    if not farm:
        return None, Response(
            {"ok": False, "error": "farm is required", "message": "لا توجد منشأة مرتبطة بحسابك."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return farm, None


@api_view(["GET"])
@authentication_classes([TokenAuthentication])
@permission_classes([IsAuthenticated])
def stock(request):
    farm, denied = _guard(request, "transactions.view_transaction")
    if denied:
        return denied

    payload = _stock_payload_for_farm(farm)

    return Response(
        {
            "ok": True,
            "farm": {
                "id": farm.id,
                "name": farm.name,
            },
            "items": payload["items"],
            "by_kind": payload["by_kind"],
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@authentication_classes([TokenAuthentication])
@permission_classes([IsAuthenticated])
def purchase(request):
    farm, denied = _guard(request, "transactions.add_transaction")
    if denied:
        return denied

    data, bad = _payload(request)
    if bad:
        return bad
    try:
        tx, created = services.create_purchase(
            farm=farm,
            user=request.user,
            kind=data.get("kind"),
            cls=data.get("livestock_class") or data.get("cls") or LivestockClass.NONE,
            quantity=data.get("quantity"),
            unit_price=data.get("unit_price"),
            idempotency_key=data.get("idempotency_key"),
        )
    except services.ServiceError as err:
        return _error(err)

    return Response(
        _transaction_response(tx, idempotent=not created),
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


@api_view(["POST"])
@authentication_classes([TokenAuthentication])
@permission_classes([IsAuthenticated])
def sale(request):
    farm, denied = _guard(request, "transactions.add_transaction")
    if denied:
        return denied

    data, bad = _payload(request)
    if bad:
        return bad
    try:
        tx, created = services.create_sale(
            farm=farm,
            user=request.user,
            kind=data.get("kind"),
            cls=data.get("livestock_class") or data.get("cls") or LivestockClass.NONE,
            quantity=data.get("quantity"),
            unit_price=data.get("unit_price"),
            payment_mode=data.get("payment_mode") or PaymentMode.PAID,
            paid_amount=data.get("paid_amount"),
            method=data.get("method") or PaymentMethod.CASH,
            customer_name=data.get("customer_name"),
            customer_phone=data.get("customer_phone"),
            due_date=data.get("due_date"),
            idempotency_key=data.get("idempotency_key"),
        )
    except services.ServiceError as err:
        return _error(err)

    return Response(
        _transaction_response(tx, idempotent=not created),
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )
