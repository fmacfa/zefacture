from decimal import Decimal
from io import BytesIO

from lxml import etree
from pypdf import PdfReader

from core.common import BusinessError, json_text
from core.services import files
from core.services.documents import bill_quote, change_status, issue_invoice
from tests.test_application import ApplicationCase


class FrenchFacturXTests(ApplicationCase):
    def test_embedded_identification_terms_address_and_decimals(self):
        invoice = self.document(
            operation_category="B1", delivery_date="2026-10-25",
            lines=[{"description": "Article", "quantity": "3", "unit_price_including_tax": "1.00",
                    "vat_rate": "20.0000"}],
        )
        pdf = PdfReader(BytesIO(files.read_verified(files.generate_document(invoice))))
        root = etree.fromstring(pdf.attachments["factur-x.xml"][0])
        ns = root.nsmap

        def values(path):
            return root.xpath(path, namespaces=ns)

        number = values("//rsm:ExchangedDocument/ram:ID/text()")[0]
        self.assertEqual(number, invoice.number)
        self.assertLessEqual(len(number), 35)
        notes = {n.findtext("ram:SubjectCode", namespaces=ns): n.findtext("ram:Content", namespaces=ns)
                 for n in values("//rsm:ExchangedDocument/ram:IncludedNote[ram:SubjectCode]")}
        self.assertEqual(notes, {"PMT": self.company.collection_fee_terms, "PMD": self.company.late_payment_terms,
                                 "AAB": self.company.early_payment_terms})
        address = values("//ram:SellerTradeParty/ram:URIUniversalCommunication/ram:URIID")[0]
        self.assertEqual((address.get("schemeID"), address.text), ("0225", self.company.electronic_address))
        self.assertEqual(values("//ram:ApplicableTradeTax/ram:RateApplicablePercent/text()"), ["20", "20"])
        price = values("//ram:NetPriceProductTradePrice/ram:ChargeAmount/text()")[0]
        basis = values("//ram:NetPriceProductTradePrice/ram:BasisQuantity/text()")[0]
        self.assertLessEqual(len(price.partition(".")[2]), 6)
        self.assertEqual(Decimal(price) / Decimal(basis), Decimal("0.83333333"))
        self.assertEqual(files.xml_unit_price(Decimal("10.00000000")), ("10", "1"))
        for note in notes.values():
            self.assertIn(note, " ".join(pdf.pages[0].extract_text().split()))

    def test_legacy_draft_preserves_identity_and_can_get_a_final_number(self):
        invoice = self.document()
        seller = invoice.seller
        for field in ("electronic_address", "electronic_address_scheme", "early_payment_terms",
                      "late_payment_terms", "collection_fee_terms"):
            seller.pop(field)
        seller["name"] = "Nom conservé"
        invoice.seller_snapshot = json_text(seller)
        invoice.number = "BROUILLON-" + invoice.document_uid
        invoice.save(update_fields=["number", "seller_snapshot"])
        files.generate_document(invoice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.number, invoice.draft_reference)
        self.assertEqual(invoice.seller["name"], "Nom conservé")
        self.assertEqual(invoice.seller["late_payment_terms"], self.company.late_payment_terms)
        self.assertEqual(issue_invoice(invoice).number, "FA-2026-0001")

    def embedded(self, invoice):
        pdf = PdfReader(BytesIO(files.read_verified(files.generate_document(invoice))))
        return etree.fromstring(pdf.attachments["factur-x.xml"][0])

    def test_b2c_declares_its_processing_rule_and_does_not_charge_professional_penalties(self):
        self.customer.type = "individual"
        self.customer.save()
        invoice = self.document()
        root = self.embedded(invoice)
        notes = {note[1].text: note[0].text for note in root.xpath("//*[local-name()='IncludedNote'][*[local-name()='SubjectCode']]")}
        self.assertEqual(notes["BAR"], "B2C")
        for code in ("PMT", "PMD"):
            self.assertIn("ne s’appli", notes[code])
        self.assertEqual(notes["AAB"], self.company.early_payment_terms)

    def test_french_rate_is_never_rounded(self):
        invoice = self.document(lines=[{"description": "Article", "unit_price": 20, "vat_rate": "5.555"}])
        with self.assertRaisesMessage(BusinessError, "deux décimales"):
            files.generate_document(invoice)

    def test_french_franchise_uses_the_siren_as_tax_identifier(self):
        self.company.vat_number = ""
        self.company.vat_regime = "Franchise en base"
        self.company.save()
        invoice = self.document(lines=[{"description": "Service", "unit_price": 80, "vat_rate": 0, "vat_category_code": "E"}])
        root = self.embedded(invoice)
        self.assertEqual(root.xpath("//ram:SellerTradeParty/ram:SpecifiedTaxRegistration/ram:ID[@schemeID='FC']/text()", namespaces=root.nsmap), [self.company.siren])
        self.assertEqual(root.xpath("//ram:ExemptionReasonCode/text()", namespaces=root.nsmap), ["VATEX-FR-FRANCHISE"])

    def test_out_of_scope_foreign_invoice_preserves_the_party_records(self):
        self.customer.country_code = "US"
        self.customer.save()
        invoice = self.document(currency_code="USD", lines=[{"description": "Service", "unit_price": 250, "vat_rate": 0, "vat_category_code": "O"}])
        root = self.embedded(invoice)
        self.assertEqual(root.xpath("//ram:TaxCurrencyCode/text()", namespaces=root.nsmap), ["EUR"])
        self.assertFalse(root.xpath("//ram:SpecifiedTaxRegistration/ram:ID[@schemeID='VA']", namespaces=root.nsmap))
        self.assertEqual(invoice.seller["vat_number"], self.company.vat_number)
        self.assertEqual(Decimal(root.xpath("//ram:TaxTotalAmount[@currencyID='EUR']/text()", namespaces=root.nsmap)[0]), 0)
        self.assertEqual(len(invoice.payment_notes), 3)

    def test_foreign_taxed_quote_and_its_invoice_keep_amounts_in_both_currencies(self):
        quote = self.document("quote", currency_code="CHF", eur_exchange_rate="1.08")
        change_status(quote, "accept")
        invoice = bill_quote(self.company, self.user, quote)
        root = self.embedded(invoice)
        self.assertEqual(Decimal(root.xpath("//ram:TaxTotalAmount[@currencyID='CHF']/text()", namespaces=root.nsmap)[0]), 20)
        self.assertEqual(Decimal(root.xpath("//ram:TaxTotalAmount[@currencyID='EUR']/text()", namespaces=root.nsmap)[0]), Decimal("21.60"))
        self.assertEqual(self.client.post(invoice.url + "/taux-euro", {"eur_exchange_rate": "1.10"}).status_code, 302)
        invoice.refresh_from_db()
        self.assertEqual(invoice.accounting_vat_eur, 22)
        self.assertEqual(self.client.post(invoice.url + "/taux-euro", {"eur_exchange_rate": "-1"}).status_code, 422)
        standalone = self.document(currency_code="CHF")
        with self.assertRaisesMessage(BusinessError, "taux de change"):
            files.generate_document(standalone)
