import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from company_lookup import (
    ApiHTTPError,
    TokenProvider,
    build_output_rows,
    build_payload,
    post_api_request,
    process_input,
)


class BuildPayloadTests(unittest.TestCase):
    def test_builds_legal_and_commercial_match_payloads(self):
        row = {"input_company_name": "Acme Ltd", "location_string": "GB"}

        legal = build_payload("legal_match", row)
        commercial = build_payload("commercial_match", row)

        self.assertEqual(
            legal,
            {
                "identifiers": {
                    "legal_names": ["Acme Ltd"],
                    "commercial_names": [],
                    "address_txt": "GB",
                }
            },
        )
        self.assertEqual(
            commercial["identifiers"]["legal_names"], []
        )
        self.assertEqual(
            commercial["identifiers"]["commercial_names"], ["Acme Ltd"]
        )

    def test_builds_search_payload_with_country_filter(self):
        payload = build_payload(
            "search",
            {"input_company_name": "Acme Ltd", "input_main_country_code": "GB"},
        )

        self.assertEqual(
            payload["query"]["and"],
            [
                {
                    "attribute": "company_name",
                    "relation": "matches",
                    "value": "Acme Ltd",
                },
                {
                    "attribute": "company_location",
                    "relation": "in",
                    "value": [{"country": "GB"}],
                },
            ],
        )

    def test_rejects_missing_required_search_value(self):
        with self.assertRaisesRegex(ValueError, "input_main_country_code"):
            build_payload(
                "search",
                {"input_company_name": "Acme Ltd", "input_main_country_code": ""},
            )


class BuildOutputRowsTests(unittest.TestCase):
    def test_emits_one_row_per_match(self):
        rows = build_output_rows(
            "search",
            {"input_row_key": "row-1"},
            1,
            {"result_count": 2, "result": [{"veridion_id": "a"}, {"veridion_id": "b"}]},
        )

        self.assertEqual([row["result_index"] for row in rows], [1, 2])
        self.assertEqual(
            [row["api_result_json"] for row in rows],
            ['{"veridion_id":"a"}', '{"veridion_id":"b"}'],
        )
        self.assertEqual(rows[1]["input_row_key"], "row-1")

    def test_emits_input_row_when_no_matches(self):
        rows = build_output_rows(
            "legal_match",
            {"input_row_key": "row-2"},
            2,
            {"count": 0, "result": []},
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["result_index"], "")
        self.assertEqual(rows[0]["api_result_json"], "")
        self.assertIn('"count":0', rows[0]["api_response_json"])


class TokenProviderTests(unittest.TestCase):
    def test_reuses_token_while_it_is_valid(self):
        provider = TokenProvider("client", "secret")
        with patch(
            "company_lookup.post_request",
            return_value={"access_token": "cached-token", "expires_in": 3600},
        ) as request_token, patch("company_lookup.time.time", return_value=1000):
            self.assertEqual(provider.get(), "cached-token")
            self.assertEqual(provider.get(), "cached-token")

        request_token.assert_called_once()

    def test_refreshes_token_before_expiration(self):
        provider = TokenProvider("client", "secret")
        with patch(
            "company_lookup.post_request",
            side_effect=[
                {"access_token": "old-token", "expires_in": 3600},
                {"access_token": "new-token", "expires_in": 3600},
            ],
        ) as request_token, patch(
            "company_lookup.time.time", side_effect=[1000, 4541, 4541]
        ):
            self.assertEqual(provider.get(), "old-token")
            self.assertEqual(provider.get(), "new-token")

        self.assertEqual(request_token.call_count, 2)

    def test_refreshes_and_retries_once_after_unauthorized_response(self):
        provider = Mock()
        provider.get.side_effect = ["expired-token", "refreshed-token"]
        response = {"result": []}
        with patch(
            "company_lookup.post_request",
            side_effect=[ApiHTTPError(401, "https://api.example", "expired"), response],
        ) as api_request:
            result = post_api_request(
                "https://api.example", {"query": "company"}, provider
            )

        self.assertEqual(result, response)
        provider.invalidate.assert_called_once()
        self.assertEqual(api_request.call_count, 2)
        self.assertEqual(
            api_request.call_args_list[0].args[0].get_header("Authorization"),
            "Bearer expired-token",
        )
        self.assertEqual(
            api_request.call_args_list[1].args[0].get_header("Authorization"),
            "Bearer refreshed-token",
        )


class ProcessInputTests(unittest.TestCase):
    def test_reads_tsv_and_writes_one_row_per_match(self):
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.tsv"
            output_path = Path(directory) / "output.csv"
            with open(input_path, "w", encoding="utf-8", newline="") as input_file:
                writer = csv.writer(input_file, delimiter="\t")
                writer.writerow(["input_row_key", "input_company_name", "location_string"])
                writer.writerow(["row-1", "Acme Ltd", "GB"])

            token_provider = Mock()
            token_provider.get.return_value = "test-token"
            with patch(
                "company_lookup.post_request",
                return_value={"result": [{"id": "a"}, {"id": "b"}]},
            ):
                process_input(
                    "legal_match", input_path, output_path, token_provider
                )

            with open(output_path, "r", encoding="utf-8", newline="") as output_file:
                rows = list(csv.DictReader(output_file))
            self.assertEqual(len(rows), 2)
            self.assertEqual([row["result_index"] for row in rows], ["1", "2"])
            self.assertEqual([row["input_row_key"] for row in rows], ["row-1", "row-1"])


if __name__ == "__main__":
    unittest.main()
