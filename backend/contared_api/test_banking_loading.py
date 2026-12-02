from unittest.mock import MagicMock, patch
from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate
from contared_api.authentication import SupabaseUser
from contared_api.banking import AccountListCreateView, _visible_catalog_rows


class BankingLoadingTests(SimpleTestCase):
    def test_retired_catalog_entries_are_excluded_for_the_selected_scope_in_one_lookup(self):
        cursor = MagicMock()
        cursor.fetchall.return_value = [("retired",)]
        scope = {"company_id": "company", "country_code": "GT"}
        rows = [("existing", "111", "Bank", "Alias", "GTQ"), ("retired", "222", "Bank", "Alias", "GTQ"), ("available", "333", "Bank", "Alias", "GTQ")]
        visible = _visible_catalog_rows(cursor, scope, rows, {"111"}, 1, True)
        self.assertEqual([row[0] for row in visible], ["available"])
        cursor.execute.assert_called_once()
        sql, params = cursor.execute.call_args.args
        self.assertIn("empresa_id=%s AND pais_codigo=%s", sql)
        self.assertEqual(params, ["company", "GT", ["retired", "available"]])

    def test_existing_accounts_do_not_require_retirement_queries(self):
        cursor = MagicMock()
        self.assertEqual(_visible_catalog_rows(cursor, {"company_id": "company", "country_code": "GT"}, [("existing", "111")], {"111"}, 1, True), [])
        cursor.execute.assert_not_called()

    def test_sv_uses_the_account_ending_and_preserves_available_entries(self):
        cursor = MagicMock()
        rows = [("existing", "Bank", "0386"), ("available", "Other", "6715")]
        result = _visible_catalog_rows(cursor, {"company_id": "company", "country_code": "SV"}, rows, {"0386"}, 2, False)
        self.assertEqual(result, [rows[1]])
        cursor.execute.assert_not_called()
