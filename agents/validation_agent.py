import logging
import re
import sqlite3
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from core.config import DATABASE_PATH, DEFAULT_CURRENCY
from core.llm import LLMClient, LLMError
from core.schemas import InventoryCheck, Issue, Schema, ValidationResult
from core.state import InvoiceState
from tools.inventory_tools import get_inventory_item, make_inventory_tool


logger = logging.getLogger(__name__)
CENT = Decimal("0.01")
ZERO = Decimal("0")
MAX_VALUE = Decimal("1000000000000")


class InventoryAssessment(Schema):
    summary: str


def round_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def add_issue(
    result: ValidationResult,
    code: str,
    message: str,
    severity: str = "ERROR",
    field: str | None = None,
):
    if any(issue.code == code and issue.field == field for issue in result.issues):
        return
    result.issues.append(Issue(code=code, message=message, severity=severity, field=field))


def validate_required_fields(invoice, result: ValidationResult):
    for field in ("invoice_id", "vendor", "due_date", "amount", "currency"):
        value = getattr(invoice, field)
        if value is None or (isinstance(value, str) and not value.strip()):
            add_issue(
                result, "MISSING_REQUIRED_FIELD",
                f"Required field is missing: {field}", field=field,
            )
    if not invoice.items:
        add_issue(result, "MISSING_LINE_ITEMS", "Invoice contains no line items.", field="items")


def validate_dates(invoice, result: ValidationResult, as_of: date):
    if (
        invoice.invoice_date is not None
        and invoice.due_date is not None
        and invoice.due_date < invoice.invoice_date
    ):
        add_issue(result, "INVALID_DUE_DATE", "Due date precedes invoice date.", field="due_date")
    if invoice.due_date is not None and invoice.due_date < as_of:
        add_issue(
            result, "OVERDUE_INVOICE", "Invoice is past its due date.",
            severity="WARNING", field="due_date",
        )
    if invoice.invoice_date is not None and invoice.invoice_date > as_of:
        add_issue(
            result, "FUTURE_INVOICE_DATE", "Invoice date is in the future.",
            severity="REVIEW", field="invoice_date",
        )


def validate_currency(invoice, result: ValidationResult):
    if invoice.currency and invoice.currency != DEFAULT_CURRENCY:
        add_issue(
            result, "UNSUPPORTED_CURRENCY",
            f"Currency {invoice.currency} requires review.",
            severity="REVIEW", field="currency",
        )


def validate_line_items(invoice, result: ValidationResult) -> tuple[dict[str, Decimal], Decimal | None]:
    quantities = defaultdict(Decimal)
    calculated_subtotal = ZERO
    complete = bool(invoice.items)

    for index, item in enumerate(invoice.items):
        prefix = f"items[{index}]"
        name = item.item_name
        quantity = item.quantity
        price = item.unit_price
        valid_name = bool(name and name.strip())
        if not valid_name:
            add_issue(result, "MISSING_ITEM_NAME", "Line item has no product name.", field=f"{prefix}.item_name")

        valid_quantity = (
            quantity is not None and ZERO < quantity <= MAX_VALUE
            and quantity == quantity.to_integral_value()
        )
        if not valid_quantity:
            add_issue(
                result, "INVALID_QUANTITY", "Quantity must be a positive whole number.",
                field=f"{prefix}.quantity",
            )

        valid_price = price is not None and ZERO <= price <= MAX_VALUE
        if not valid_price:
            add_issue(result, "INVALID_UNIT_PRICE", "Unit price is missing or invalid.", field=f"{prefix}.unit_price")

        if valid_name and valid_quantity:
            quantities[name] += quantity
        if not valid_quantity or not valid_price:
            complete = False
            continue

        expected = round_money(quantity * price)
        calculated_subtotal += expected
        if item.line_total is not None:
            if not ZERO <= item.line_total <= MAX_VALUE:
                add_issue(
                    result, "INVALID_LINE_TOTAL", "Line total is outside permitted limits.",
                    field=f"{prefix}.line_total",
                )
            elif round_money(item.line_total) != expected:
                add_issue(
                    result, "LINE_TOTAL_MISMATCH",
                    f"Expected line total {expected}, received {item.line_total}.",
                    field=f"{prefix}.line_total",
                )

    subtotal = calculated_subtotal if complete else None
    return dict(quantities), subtotal


def validate_financials(invoice, calculated_subtotal: Decimal | None, result: ValidationResult):
    valid_amount = invoice.amount is not None and ZERO < invoice.amount <= MAX_VALUE
    if not valid_amount:
        add_issue(
            result, "INVALID_INVOICE_AMOUNT",
            "Invoice amount must be positive and within limits.", field="amount",
        )
    valid_components = True
    for field in ("subtotal", "tax_amount", "shipping", "discount"):
        value = getattr(invoice, field)
        if value is not None and not ZERO <= value <= MAX_VALUE:
            valid_components = False
            add_issue(result, "INVALID_FINANCIAL_COMPONENT", f"Invalid value for {field}.", field=field)

    tax_rate = invoice.tax_rate
    if tax_rate is not None and not ZERO <= tax_rate <= Decimal("1"):
        valid_components = False
        add_issue(result, "INVALID_TAX_RATE", "Tax rate must be between 0 and 1.", field="tax_rate")

    if calculated_subtotal is None:
        add_issue(
            result, "FINANCIAL_RECONCILIATION_INCOMPLETE",
            "Cannot calculate subtotal from invalid line items.", field="subtotal",
        )
        return
    if not valid_components:
        return

    if invoice.subtotal is not None and round_money(invoice.subtotal) != calculated_subtotal:
        add_issue(
            result, "SUBTOTAL_MISMATCH",
            f"Calculated subtotal is {calculated_subtotal}, received {invoice.subtotal}.",
            field="subtotal",
        )

    tax = invoice.tax_amount
    if tax_rate is not None:
        expected_tax = round_money(calculated_subtotal * tax_rate)
        if tax is not None:
            if round_money(tax) != expected_tax:
                add_issue(
                    result, "TAX_AMOUNT_MISMATCH",
                    f"Expected tax {expected_tax}, received {tax}.", field="tax_amount",
                )
        else:
            tax = expected_tax

    tax = tax if tax is not None else ZERO
    shipping = invoice.shipping or ZERO
    discount = invoice.discount or ZERO
    expected_total = round_money(calculated_subtotal + tax + shipping - discount)
    result.expected_total = expected_total
    if valid_amount:
        result.total_difference = round_money(invoice.amount - expected_total)
        if result.total_difference != ZERO:
            add_issue(
                result, "TOTAL_MISMATCH",
                f"Expected {expected_total}, received {invoice.amount}. Difference: {result.total_difference}.",
                field="amount",
            )


def investigate_inventory(
    quantities: dict[str, Decimal],
    db_path: str | Path,
    result: ValidationResult,
    llm: LLMClient | None = None,
) -> bool:
    cache = {}
    if llm is not None and quantities:
        tool = make_inventory_tool(db_path, set(quantities), cache)
        requested = "\n".join(f"{name}: {quantity}" for name, quantity in quantities.items())
        try:
            assessment = llm.complete_structured(
                system_prompt=(
                    "Investigate invoice inventory. Call get_inventory_item once "
                    "for each product. Summarize whether available stock satisfies "
                    "the requested quantities. Do not invent inventory values."
                ),
                user_prompt=requested,
                output_schema=InventoryAssessment,
                tools=[tool],
                max_attempts=2,
                max_tool_rounds=6,
                max_tool_calls=12,
                tools_complete=lambda: all(name in cache for name in quantities),
            )
            logger.info("Inventory assessment: %s", assessment.summary)
            if not all(name in cache for name in quantities):
                add_issue(
                    result, "MODEL_INVENTORY_CHECK_INCOMPLETE",
                    "Model did not look up every product; completing deterministic verification.",
                    severity="WARNING", field="items",
                )
        except LLMError:
            add_issue(
                result, "MODEL_INVENTORY_CHECK_FAILED",
                "Using deterministic inventory verification.", severity="WARNING", field="items",
            )

    try:
        for name, requested in quantities.items():
            if name not in cache:
                cache[name] = get_inventory_item(name, db_path)
            stock = cache[name]["stock"]
            if stock is None:
                status = "UNKNOWN_ITEM"
                add_issue(result, status, f"Product not found: {name}", field=f"inventory.{name}")
            elif stock == 0:
                status = "OUT_OF_STOCK"
                add_issue(result, status, f"{name} has no available inventory.", field=f"inventory.{name}")
            elif requested > stock:
                status = "INSUFFICIENT_STOCK"
                add_issue(
                    result, status, f"{name}: requested {requested}, available {stock}.",
                    field=f"inventory.{name}",
                )
            else:
                status = "PASS"
            result.inventory_checks.append(InventoryCheck(
                item_name=name, requested_quantity=requested,
                available_stock=stock, status=status,
            ))
    except (sqlite3.Error, OSError):
        logger.exception("Inventory lookup failed.")
        add_issue(result, "INVENTORY_LOOKUP_FAILED", "Unable to verify inventory against SQLite.", field="inventory")
        return False
    return True


def validate_fraud_indicators(source_text: str, result: ValidationResult):
    text = source_text.casefold()
    urgent = re.search(r"\b(urgent|immediately|asap|yesterday)\b", text)
    wire = re.search(r"\bwire\b", text)
    bypass = re.search(r"\b(bypass|skip)\s+(the\s+)?(approval|verification|validation)\b", text)
    if (urgent and wire) or bypass:
        add_issue(
            result, "SUSPICIOUS_PAYMENT_INSTRUCTIONS",
            "Document contains potentially suspicious instructions.",
            severity="REVIEW", field="notes",
        )


def validation_node(
    state: InvoiceState,
    llm: LLMClient | None = None,
    db_path: str | Path = DATABASE_PATH,
    as_of: date | None = None,
) -> InvoiceState:
    extraction = state.get("extraction")
    result = ValidationResult()
    if extraction is not None:
        result.issues.extend(extraction.issues)
    if extraction is None or extraction.invoice is None:
        add_issue(result, "EXTRACTION_UNAVAILABLE", "No extracted invoice is available.")
        return {"validation": result, "status": "FAILED"}

    invoice = extraction.invoice
    validate_required_fields(invoice, result)
    validate_dates(invoice, result, as_of or date.today())
    validate_currency(invoice, result)
    quantities, subtotal = validate_line_items(invoice, result)
    validate_financials(invoice, subtotal, result)
    result.completed = investigate_inventory(quantities, db_path, result, llm)
    validate_fraud_indicators(state.get("raw_text", ""), result)
    logger.info(
        "Validation completed: id=%s passed=%s issues=%s",
        invoice.invoice_id, result.passed, len(result.issues),
    )
    return {"validation": result, "status": "PROCESSING" if result.completed else "FAILED"}