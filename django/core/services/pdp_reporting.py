from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.conf import settings

from core.common import BusinessError
from . import files, pdp
from .calculations import calculate


ENDPOINT = "/v1.beta/b2bint_invoices"
OPERATION = "b2bint"


def reporting_only(document):
    buyer = document.buyer
    return (
        document.french_sale_invoice and buyer.get("type") == "business"
        and buyer.get("country_code") not in (None, "", "FR")
        and (not buyer.get("electronic_address") or buyer.get("electronic_address_scheme") in ("", None, "EM")
             or document.lines.filter(vat_category_code="O").exists())
    )


def party(snapshot):
    country = snapshot["country_code"]
    vat = snapshot.get("vat_number")
    if country == "FR":
        identifier, scheme = snapshot.get("siren"), "0002"
    elif country in pdp.VIES_PREFIXES or country == "GR":
        identifier, scheme = vat, "0223"
    else:
        # AFNOR BR-FR-MAP-16 defines the non-EU reporting identifier.
        identifier, scheme = country + snapshot["name"][:16], "0227"
    if not identifier:
        raise BusinessError("Complétez le SIREN du vendeur et l’identifiant TVA du client de l’Union européenne pour l’e-reporting.")
    data = {"country": country, "company_id": identifier, "company_id_scheme_id": scheme}
    if vat:
        data.update(tax_registration_id=vat, tax_registration_id_qualifying_id="VAT")
    return data


def report_data(document):
    if not document.operation_category:
        raise BusinessError("Précisez la nature de l’opération sur le devis ou la facture pour l’e-reporting.")
    calculated = calculate(list(document.lines.values()), document.global_discount_type, document.global_discount_value)
    fx = files.xml_data(document, calculated)
    data = {
        "direction": "out", "number": fx["BT-1"], "issue_date": fx["BT-2"],
        "due_date": fx["BT-9"], "type_code": fx["BT-3"], "currency_code": fx["BT-5"],
        "tax_due_date_type_code": fx.get("BT-8", ""),
        "business_process": {"id": document.operation_category, "type_id": "urn:cen.eu:en16931:2017"},
        "seller": party(document.seller), "buyer": party(document.buyer),
        "total": {"tax_exclusive_amount": fx["BT-109"], "tax_amount": fx.get("BT-111", fx["BT-110"]),
                  "currency_code": fx.get("BT-6", fx["BT-5"])},
        "tax_subtotals": [], "lines": [], "notes": [],
    }
    for note in fx.get("BG-1", []):
        entry = {"content": note["BT-22"]}
        if "BT-21" in note:
            entry["subject"] = note["BT-21"]
        data["notes"].append(entry)
    for tax in fx["BG-23"]:
        # The reporting API requires a numeric percentage even for category O,
        # whose EN16931 invoice must omit BT-119.
        category = {"code": tax["BT-118"], "percent": tax.get("BT-119", "0")}
        for bt, key in (("BT-120", "exemption_reason"), ("BT-121", "exemption_reason_code")):
            if bt in tax:
                category[key] = tax[bt]
        data["tax_subtotals"].append({"taxable_amount": tax["BT-116"], "tax_amount": tax["BT-117"], "tax_category": category})
    for line in fx["BG-25"]:
        price = Decimal(line["BT-146"]) / Decimal(line["BT-149"])
        item = {"billed_quantity": line["BT-129"], "billed_quantity_unit_code": line["BT-130"],
                "product_name": line["BT-153"], "price": {"amount": format(price, "f")}}
        if line.get("BG-27"):
            item["allowance_or_charges"] = [{"charge_indicator": False, "amount": row["amount"]} for row in line["BG-27"]]
        data["lines"].append(item)
    if fx.get("BG-20"):
        data["allowance_or_charges"] = [
            {"charge_indicator": False, "amount": row["amount"], "tax_category_code": row["vat_category_code"],
             **({"tax_percent": row["vat_rate"]} if "vat_rate" in row else {})} for row in fx["BG-20"]
        ]
    if fx.get("BT-72") or fx.get("BG-13"):
        delivery = {"date": fx["BT-72"]} if fx.get("BT-72") else {}
        if address := fx.get("BG-13"):
            delivery["location"] = {key: address[bt] for bt, key in (
                ("addr_l1", "line_one"), ("addr_l2", "line_two"), ("city", "city_name"),
                ("postcode", "postal_zone"), ("country_code", "country_id"),
            ) if address.get(bt)}
        data["deliveries"] = [delivery]
    if fx.get("BG-3"):
        data["references"] = [{"ref_id": ref["BT-25"], "issue_date": ref["BT-26"]} for ref in fx["BG-3"]]
    return data


def receipt_id(row, expected):
    if not isinstance(row, dict):
        raise BusinessError("Réponse d’e-reporting SUPERPDP invalide.", 502)
    try:
        matches = (
            all(row[k] == expected[k] for k in ("number", "direction", "issue_date", "currency_code", "type_code"))
            and all(row[side]["company_id"] == expected[side]["company_id"]
                    and row[side]["country"] == expected[side]["country"] for side in ("seller", "buyer"))
            and row["total"]["currency_code"] == expected["total"]["currency_code"]
            and all(Decimal(row["total"][k]) == Decimal(expected["total"][k]) for k in ("tax_amount", "tax_exclusive_amount"))
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        matches = False
    if not matches:
        raise BusinessError("Les identifiants ou les montants de l’e-reporting reçu diffèrent de la facture.", 409)
    return pdp.identifier(row.get("id"))


def reconcile(session, token, expected):
    cursor = 0
    for _ in range(settings.SUPERPDP_MAX_SYNC_PAGES):
        params = {"order": "desc", "limit": 100}
        if cursor:
            params["ending_before_id"] = cursor
        page = pdp.request(session, "GET", ENDPOINT + "?" + urlencode(params), token)
        for row in page["data"]:
            if row.get("direction") == "out" and row.get("number") == expected["number"]:
                return receipt_id(row, expected)
        if not page["has_more"]:
            return None
        cursor = pdp.identifier(page["data"][-1]["id"])
    raise BusinessError("L’historique d’e-reporting vérifié est incomplet. La déclaration reste en attente de rapprochement.", 409)
