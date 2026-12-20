import csv
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from company_lookup import (
    ApiHTTPError,
    ApiTimeoutError,
    RequestPacer,
    TokenProvider,
    build_output_rows,
    build_payload,
    flatten_json,
    main,
    post_api_request,
    prepare_unsearched_commercial_input,
    process_input,
    validate_headers,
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
            [row["api.result.veridion_id"] for row in rows], ["a", "b"]
        )
        self.assertEqual(rows[1]["input_row_key"], "row-1")
        self.assertEqual(rows[0]["api.result_count"], 2)

    def test_emits_input_row_when_no_matches(self):
        rows = build_output_rows(
            "legal_match",
            {"input_row_key": "row-2"},
            2,
            {"count": 0, "result": []},
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["result_index"], "")
        self.assertEqual(rows[0]["api.count"], 0)


class FlattenJsonTests(unittest.TestCase):
    def test_flattens_objects_and_keeps_arrays_as_json(self):
        columns = flatten_json(
            {
                "match_details": {"confidence_score": 0.95},
                "registry_ids": ["123", "456"],
                "optional": None,
            },
            "api.result",
        )

        self.assertEqual(columns["api.result.match_details.confidence_score"], 0.95)
        self.assertEqual(columns["api.result.registry_ids"], '["123","456"]')
        self.assertIsNone(columns["api.result.optional"])

    def test_rejects_input_columns_reserved_for_api_output(self):
        with self.assertRaisesRegex(ValueError, "api.result.id"):
            validate_headers(
                "input.csv",
                ["input_company_name", "location_string", "api.result.id"],
                ("input_company_name", "location_string"),
            )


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
        with patch("company_lookup.api_request_pacer"), patch(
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

    def test_waits_and_retries_after_rate_limit(self):
        provider = Mock()
        provider.get.return_value = "test-token"
        response = {"result": []}
        with patch("company_lookup.api_request_pacer"), patch(
            "company_lookup.post_request",
            side_effect=[
                ApiHTTPError(
                    429, "https://api.example", "rate limited", retry_after=1
                ),
                response,
            ],
        ) as api_request, patch("company_lookup.time.sleep") as sleep:
            result = post_api_request(
                "https://api.example", {"query": "company"}, provider
            )

        self.assertEqual(result, response)
        sleep.assert_called_once_with(1)
        self.assertEqual(api_request.call_count, 2)

    def test_retries_a_timed_out_request(self):
        provider = Mock()
        provider.get.return_value = "test-token"
        response = {"result": []}
        with patch("company_lookup.api_request_pacer"), patch(
            "company_lookup.post_request",
            side_effect=[
                ApiTimeoutError("request timed out"),
                response,
            ],
        ) as api_request, patch("company_lookup.time.sleep") as sleep:
            result = post_api_request(
                "https://api.example", {"query": "company"}, provider
            )

        self.assertEqual(result, response)
        sleep.assert_called_once_with(2)
        self.assertEqual(api_request.call_count, 2)


class RequestPacerTests(unittest.TestCase):
    def test_waits_to_enforce_request_interval(self):
        pacer = RequestPacer(interval=0.5)
        with patch(
            "company_lookup.time.monotonic", side_effect=[10, 10, 10.1, 10.6]
        ), patch("company_lookup.time.sleep") as sleep:
            pacer.wait()
            pacer.wait()

        sleep.assert_called_once()
        self.assertAlmostEqual(sleep.call_args.args[0], 0.4)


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
            self.assertEqual([row["api.result.id"] for row in rows], ["a", "b"])
            self.assertNotIn("api_result_json", rows[0])

    def test_resumes_from_saved_rows_after_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "search.csv"
            output_path = Path(directory) / "search_results.csv"
            with open(input_path, "w", encoding="utf-8", newline="") as input_file:
                writer = csv.writer(input_file)
                writer.writerow(["input_company_name", "input_main_country_code"])
                writer.writerow(["First", "GB"])
                writer.writerow(["Second", "GB"])
                writer.writerow(["Third", "GB"])

            first_response = {
                "result_count": 1,
                "result": [{"veridion_id": "first-id"}],
            }
            token_provider = Mock()
            with patch(
                "company_lookup.post_api_request",
                side_effect=[first_response, RuntimeError("simulated failure")],
            ):
                with self.assertRaisesRegex(RuntimeError, "data row 2"):
                    process_input("search", input_path, output_path, token_provider)

            checkpoint_path = Path(f"{output_path}.checkpoint.jsonl")
            self.assertTrue(checkpoint_path.exists())
            resume_calls = []

            def search_from_input_row(url, payload, provider):
                name = payload["query"]["and"][0]["value"]
                resume_calls.append(name)
                return {
                    "result_count": 1,
                    "result": [{"veridion_id": f"{name.lower()}-id"}],
                }

            with patch(
                "company_lookup.post_api_request",
                side_effect=search_from_input_row,
            ):
                process_input("search", input_path, output_path, token_provider)

            self.assertEqual(resume_calls, ["Second", "Third"])
            with open(output_path, "r", encoding="utf-8", newline="") as output_file:
                rows = list(csv.DictReader(output_file))
            self.assertEqual(
                [row["api.result.veridion_id"] for row in rows],
                ["first-id", "second-id", "third-id"],
            )
            self.assertFalse(checkpoint_path.exists())

    def test_prepares_only_unsearched_rows_with_location_string(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / "output"
            output_dir.mkdir()
            input_path = Path(directory) / "search.csv"
            with open(input_path, "w", encoding="utf-8", newline="") as input_file:
                writer = csv.writer(input_file)
                writer.writerow(
                    [
                        "input_company_name",
                        "input_main_country_code",
                        "input_main_country",
                        "input_main_region",
                        "input_main_city",
                        "input_main_postcode",
                        "input_main_street",
                        "input_main_street_number",
                    ]
                )
                writer.writerow(["Searched", "GB", "UK", "", "", "", "", ""])
                writer.writerow(["Unsearched", "null", "UK", "London", "", "", "Road", "7"])

            with patch(
                "company_lookup.post_api_request",
                side_effect=[
                    {"result_count": 1, "result": [{"veridion_id": "searched-id"}]},
                    RuntimeError("simulated failure"),
                ],
            ):
                with self.assertRaisesRegex(RuntimeError, "data row 2"):
                    process_input(
                        "search",
                        input_path,
                        output_dir / "search_results.csv",
                        Mock(),
                    )

            remaining_path = prepare_unsearched_commercial_input(input_path, output_dir)
            with open(remaining_path, "r", encoding="utf-8", newline="") as input_file:
                remaining = list(csv.DictReader(input_file))
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0]["input_company_name"], "Unsearched")
            self.assertEqual(remaining[0]["location_string"], "UK, London, Road, 7")
            with open(
                output_dir / "search_results.csv", "r", encoding="utf-8", newline=""
            ) as search_file:
                saved_search = list(csv.DictReader(search_file))
            self.assertEqual(len(saved_search), 1)
            self.assertEqual(
                saved_search[0]["api.result.veridion_id"], "searched-id"
            )


class MainTests(unittest.TestCase):
    def test_only_search_processes_search_and_recombines_existing_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            for filename in (
                "legal_matches.csv",
                "commercial_matches.csv",
                "search_results.csv",
            ):
                (output_dir / filename).write_text("header\n", encoding="utf-8")

            with patch.dict(
                os.environ,
                {
                    "VERIDION_CLIENT_ID": "test-client",
                    "VERIDION_CLIENT_SECRET": "test-secret",
                },
            ), patch("company_lookup.process_input") as process, patch(
                "company_lookup.combine_outputs"
            ) as combine:
                main(
                    [
                        "--only",
                        "search",
                        "--search-input",
                        "companies.csv",
                        "--output-dir",
                        directory,
                    ]
                )

        self.assertEqual(process.call_count, 1)
        self.assertEqual(process.call_args.args[0], "search")
        self.assertEqual(process.call_args.args[1], "companies.csv")
        self.assertEqual(combine.call_count, 1)

    def test_combines_four_files_after_separate_commercial_run(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            inputs = []
            for index in range(4):
                path = output_dir / f"result-{index}.csv"
                path.write_text("header\n", encoding="utf-8")
                inputs.append(str(path))
            separate_output = output_dir / "commercial_matches_unsearched.csv"

            with patch.dict(
                os.environ,
                {
                    "VERIDION_CLIENT_ID": "test-client",
                    "VERIDION_CLIENT_SECRET": "test-secret",
                },
            ), patch("company_lookup.process_input") as process, patch(
                "company_lookup.combine_outputs"
            ) as combine:
                main(
                    [
                        "--only",
                        "commercial",
                        "--commercial-input",
                        "remaining.csv",
                        "--commercial-output",
                        str(separate_output),
                        "--combine-files",
                        *inputs,
                        "--output-dir",
                        directory,
                    ]
                )

        self.assertEqual(process.call_args.args[0], "commercial_match")
        self.assertEqual(process.call_args.args[2], separate_output)
        self.assertEqual(combine.call_args.args[0], [Path(path) for path in inputs])


if __name__ == "__main__":
    unittest.main()
