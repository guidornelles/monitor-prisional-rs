"""Financial boundary checks for the exploratory collectors (stdlib only)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coletar_complementos import write_csv
from coletar_fundo_a_fundo import classify_movement, page_all


class CollectorBoundaries(unittest.TestCase):
    def credit(self, description="Ordem Bancária", kind="C"):
        return {"tipo_operacao": kind, "descricao": description,
                "contraparte_nome_api": "MINISTÉRIO DA JUSTIÇA E SEGURANÇA PÚBLICA", "contraparte_tipo_api": "CNPJ"}

    def test_only_identified_incoming_order_is_federal_credit(self):
        self.assertEqual(classify_movement(self.credit()), "credito_mjsp_identificado")
        self.assertNotEqual(classify_movement(self.credit(kind="D")), "credito_mjsp_identificado")
        unknown = self.credit()
        unknown["contraparte_nome_api"] = "Outro órgão"
        self.assertNotEqual(classify_movement(unknown), "credito_mjsp_identificado")

    def test_investments_redemptions_and_cancellations_are_not_new_receipts(self):
        for label in ("Resgate automático Ordem Bancária", "Aplicação financeira Ordem Bancária", "ORDEM BANC CANCELADA", "Estorno Ordem Bancária"):
            self.assertNotEqual(classify_movement(self.credit(label)), "credito_mjsp_identificado", label)

    def test_empty_result_does_not_leave_previous_values(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "result.csv"
            write_csv(target, [{"valor": 12}])
            write_csv(target, [])
            self.assertNotIn("12", target.read_text(encoding="utf-8-sig"))

    def test_pagination_rejects_missing_or_repeated_pages(self):
        wrong_page = {"data": [], "page_number": 2, "total_pages": 2, "total_items": 0}
        with patch("coletar_fundo_a_fundo.fetch", return_value=json.dumps(wrong_page).encode()):
            with self.assertRaisesRegex(ValueError, "different page"):
                page_all("/test")
        incomplete = {"data": [], "page_number": 1, "total_pages": 1, "total_items": 1}
        with patch("coletar_fundo_a_fundo.fetch", return_value=json.dumps(incomplete).encode()):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                page_all("/test")


if __name__ == "__main__":
    unittest.main()
