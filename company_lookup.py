#!/usr/bin/env python3
"""Run Veridion company match and search requests for CSV inputs."""

import argparse
import base64
import csv
import datetime
import email.utils
import json
import os
import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


TOKEN_URL = "https://auth.veridion.com/oauth2/token"
MATCH_URL = "https://data.veridion.com/match/v6/companies"
SEARCH_URL = "https://data.veridion.com/search/v5/companies"
API_REQUEST_INTERVAL_SECONDS = 0.5
MAX_RATE_LIMIT_RETRIES = 5
MAX_TIMEOUT_RETRIES = 3
HTTP_TIMEOUT_SECONDS = 60
OUTPUT_FIELDS = (
    "operation",
    "source_row_number",
    "result_index",
)


class ApiHTTPError(RuntimeError):
    def __init__(self, status_code, url, detail, retry_after=None):
        super().__init__(f"HTTP {status_code} from {url}: {detail}")
        self.status_code = status_code
        self.retry_after = retry_after


class ApiTimeoutError(RuntimeError):
    pass


class RequestPacer:
    def __init__(self, interval=API_REQUEST_INTERVAL_SECONDS):
        self.interval = interval
        self._last_request_at = None

    def wait(self):
        now = time.monotonic()
        if self._last_request_at is not None:
            delay = self.interval - (now - self._last_request_at)
            if delay > 0:
                time.sleep(delay)
        self._last_request_at = time.monotonic()


api_request_pacer = RequestPacer()


@contextmanager
def read_csv_rows(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as input_file:
        sample = input_file.read(8192)
        input_file.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(input_file, dialect=dialect)
        if not reader.fieldnames:
            raise ValueError(f"{path}: input file is empty or has no header")
        yield reader.fieldnames, reader


def validate_headers(path, headers, required):
    missing = sorted(set(required) - set(headers))
    if missing:
        raise ValueError(f"{path}: missing required column(s): {', '.join(missing)}")
    conflicts = sorted(set(headers) & set(OUTPUT_FIELDS))
    conflicts.extend(header for header in headers if header.startswith("api."))
    if conflicts:
        raise ValueError(
            f"{path}: input column(s) are reserved for output: "
            f"{', '.join(sorted(set(conflicts)))}"
        )


class TokenProvider:
    def __init__(self, client_id, client_secret):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token = None
        self._expires_at = 0

    def get(self):
        if self._token and time.time() < self._expires_at - 60:
            return self._token

        credentials = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        basic_auth = base64.b64encode(credentials).decode("ascii")
        request = Request(
            TOKEN_URL,
            data=urlencode(
                {"grant_type": "client_credentials", "scope": "api:use"}
            ).encode("ascii"),
            headers={
                "Authorization": f"Basic {basic_auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        response = post_request(request)
        token = response.get("access_token")
        if not token:
            raise ValueError("Token response did not contain an access_token")
        try:
            lifetime = float(response.get("expires_in", 3600))
        except (TypeError, ValueError) as error:
            raise ValueError("Token response contains an invalid expires_in") from error
        self._token = token
        self._expires_at = time.time() + lifetime
        return self._token

    def invalidate(self):
        self._token = None
        self._expires_at = 0


def post_request(request):
    try:
        with urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        retry_after = parse_retry_after((error.headers or {}).get("Retry-After"))
        raise ApiHTTPError(
            error.code, request.full_url, detail, retry_after=retry_after
        ) from error
    except (TimeoutError, socket.timeout) as error:
        raise ApiTimeoutError(
            f"Request to {request.full_url} timed out after "
            f"{HTTP_TIMEOUT_SECONDS} seconds"
        ) from error
    except URLError as error:
        if isinstance(error.reason, (TimeoutError, socket.timeout)):
            raise ApiTimeoutError(
                f"Request to {request.full_url} timed out after "
                f"{HTTP_TIMEOUT_SECONDS} seconds"
            ) from error
        raise
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object from {request.full_url}")
    return data


def parse_retry_after(value):
    if not value:
        return None
    try:
        return max(0, float(value))
    except ValueError:
        try:
            retry_at = email.utils.parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
            return max(
                0,
                (retry_at - datetime.datetime.now(datetime.timezone.utc)).total_seconds(),
            )
        except (TypeError, ValueError, OverflowError):
            return None


def post_api_request(url, payload, token_provider):
    auth_retry = False
    rate_limit_retries = 0
    timeout_retries = 0
    while True:
        api_request_pacer.wait()
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token_provider.get()}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            return post_request(request)
        except ApiTimeoutError:
            if timeout_retries >= MAX_TIMEOUT_RETRIES:
                raise
            time.sleep(2**(timeout_retries + 1))
            timeout_retries += 1
        except ApiHTTPError as error:
            if error.status_code == 401 and not auth_retry:
                token_provider.invalidate()
                auth_retry = True
                continue
            if (
                error.status_code == 429
                and rate_limit_retries < MAX_RATE_LIMIT_RETRIES
            ):
                delay = error.retry_after
                if delay is None:
                    delay = min(2**rate_limit_retries, 30)
                time.sleep(delay)
                rate_limit_retries += 1
                continue
            raise


def build_payload(operation, row):
    company_name = row["input_company_name"].strip()
    if not company_name:
        raise ValueError("input_company_name cannot be empty")

    if operation in ("legal_match", "commercial_match"):
        location = row["location_string"].strip()
        if not location:
            raise ValueError("location_string cannot be empty")
        identifiers = {
            "legal_names": [company_name] if operation == "legal_match" else [],
            "commercial_names": (
                [company_name] if operation == "commercial_match" else []
            ),
            "address_txt": location,
        }
        return {"identifiers": identifiers}

    country = row["input_main_country_code"].strip()
    if not country:
        raise ValueError("input_main_country_code cannot be empty")
    return {
        "module": "company_lookup",
        "query": {
            "and": [
                {
                    "attribute": "company_name",
                    "relation": "matches",
                    "value": company_name,
                },
                {
                    "attribute": "company_location",
                    "relation": "in",
                    "value": [{"country": country}],
                },
            ]
        },
    }


def build_output_rows(operation, source_row, source_row_number, response):
    results = response.get("result")
    if not isinstance(results, list):
        raise ValueError("API response did not contain a result list")

    response_metadata = {
        key: value for key, value in response.items() if key != "result"
    }
    metadata_columns = flatten_json(response_metadata, "api")
    output_rows = []
    for index, result in enumerate(results, start=1):
        output_rows.append(
            {
                **metadata_columns,
                **flatten_json(result, "api.result"),
                "operation": operation,
                "source_row_number": source_row_number,
                "result_index": index,
            }
        )
    if not output_rows:
        output_rows.append(
            {
                **metadata_columns,
                "operation": operation,
                "source_row_number": source_row_number,
                "result_index": "",
            }
        )
    return [{**source_row, **row} for row in output_rows]


def flatten_json(value, prefix):
    columns = {}
    if isinstance(value, dict) and value:
        for key, child in value.items():
            columns.update(flatten_json(child, f"{prefix}.{key}"))
    elif isinstance(value, dict):
        columns[prefix] = "{}"
    elif isinstance(value, list):
        columns[prefix] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        columns[prefix] = value
    return columns


def checkpoint_metadata(operation, input_path, headers):
    stat = os.stat(input_path)
    return {
        "version": 1,
        "operation": operation,
        "input_path": str(Path(input_path).resolve()),
        "input_size": stat.st_size,
        "input_mtime_ns": stat.st_mtime_ns,
        "input_headers": list(headers),
    }


def load_checkpoint(checkpoint_path, expected_metadata, base_headers):
    api_headers = []
    completed_rows = 0
    if not checkpoint_path.exists():
        with open(checkpoint_path, "wb") as checkpoint:
            checkpoint.write(
                json.dumps(expected_metadata, ensure_ascii=False).encode("utf-8")
                + b"\n"
            )
            checkpoint.flush()
            os.fsync(checkpoint.fileno())
        return completed_rows, api_headers

    with open(checkpoint_path, "r+b") as checkpoint:
        metadata_line = checkpoint.readline()
        try:
            actual_metadata = json.loads(metadata_line)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError(
                f"{checkpoint_path}: invalid checkpoint metadata"
            ) from error
        if actual_metadata != expected_metadata:
            raise ValueError(
                f"{checkpoint_path}: checkpoint does not match this input file. "
                "Use the original unchanged input or remove the checkpoint to start over."
            )

        last_valid_position = checkpoint.tell()
        while line := checkpoint.readline():
            if not line.endswith(b"\n"):
                checkpoint.seek(last_valid_position)
                checkpoint.truncate()
                break
            try:
                entry = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise ValueError(
                    f"{checkpoint_path}: invalid checkpoint record"
                ) from error
            expected_row = completed_rows + 1
            if (
                entry.get("source_row_number") != expected_row
                or not isinstance(entry.get("output_rows"), list)
            ):
                raise ValueError(f"{checkpoint_path}: invalid checkpoint row sequence")
            for output_row in entry["output_rows"]:
                for field in output_row:
                    if field not in base_headers and field not in api_headers:
                        api_headers.append(field)
            completed_rows = expected_row
            last_valid_position = checkpoint.tell()

    return completed_rows, api_headers


def process_input(operation, input_path, output_path, token_provider):
    with read_csv_rows(input_path) as (headers, reader):
        required = (
            ("input_company_name", "location_string")
            if operation in ("legal_match", "commercial_match")
            else ("input_company_name", "input_main_country_code")
        )
        validate_headers(input_path, headers, required)
        output_headers = list(headers) + list(OUTPUT_FIELDS)
        url = MATCH_URL if operation in ("legal_match", "commercial_match") else SEARCH_URL
        checkpoint_path = Path(f"{output_path}.checkpoint.jsonl")
        metadata = checkpoint_metadata(operation, input_path, headers)
        completed_rows, api_headers = load_checkpoint(
            checkpoint_path, metadata, output_headers
        )
        if completed_rows:
            print(
                f"Resuming {input_path} from data row {completed_rows + 1} "
                f"({completed_rows} rows already saved)"
            )

        with open(checkpoint_path, "ab") as checkpoint:
            for source_row_number, row in enumerate(reader, start=1):
                if source_row_number <= completed_rows:
                    continue
                try:
                    payload = build_payload(operation, row)
                    response = post_api_request(url, payload, token_provider)
                    output_rows = build_output_rows(
                        operation, row, source_row_number, response
                    )
                    for output_row in output_rows:
                        for field in output_row:
                            if field not in output_headers and field not in api_headers:
                                api_headers.append(field)
                except (OSError, RuntimeError, ValueError) as error:
                    raise RuntimeError(
                        f"{input_path}: failed on data row {source_row_number}: {error}"
                    ) from error
                checkpoint.write(
                    json.dumps(
                        {
                            "source_row_number": source_row_number,
                            "output_rows": output_rows,
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    + b"\n"
                )
                checkpoint.flush()
                os.fsync(checkpoint.fileno())

        if checkpoint_metadata(operation, input_path, headers) != metadata:
            raise ValueError(
                f"{input_path}: input changed while processing; checkpoint retained"
            )

        output_headers.extend(api_headers)
        with open(checkpoint_path, "rb") as checkpoint, open(
            output_path, "w", encoding="utf-8", newline=""
        ) as output_file:
            checkpoint.readline()
            writer = csv.DictWriter(output_file, fieldnames=output_headers)
            writer.writeheader()
            for line in checkpoint:
                entry = json.loads(line)
                writer.writerows(entry["output_rows"])
    checkpoint_path.unlink()
    print(f"Wrote {output_path}")


def export_checkpoint(checkpoint_path, input_path, output_path, operation):
    if not checkpoint_path.is_file():
        raise ValueError(f"No saved checkpoint found at {checkpoint_path}")

    with read_csv_rows(input_path) as (headers, _):
        expected_metadata = checkpoint_metadata(operation, input_path, headers)
        base_headers = list(headers) + list(OUTPUT_FIELDS)
        completed_rows, api_headers = load_checkpoint(
            checkpoint_path, expected_metadata, base_headers
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(checkpoint_path, "rb") as checkpoint, open(
            output_path, "w", encoding="utf-8", newline=""
        ) as output_file:
            checkpoint.readline()
            writer = csv.DictWriter(
                output_file, fieldnames=base_headers + api_headers
            )
            writer.writeheader()
            for line in checkpoint:
                entry = json.loads(line)
                writer.writerows(entry["output_rows"])
    print(f"Saved {completed_rows} completed search rows to {output_path}")
    return completed_rows


def prepare_unsearched_commercial_input(search_input, output_dir):
    output_dir = Path(output_dir)
    checkpoint_path = output_dir / "search_results.csv.checkpoint.jsonl"
    search_output = output_dir / "search_results.csv"
    remaining_output = output_dir / "companies_not_searched_commercial.csv"
    completed_rows = export_checkpoint(
        checkpoint_path, search_input, search_output, "search"
    )
    location_fields = (
        "input_main_country_code",
        "input_main_country",
        "input_main_region",
        "input_main_city",
        "input_main_postcode",
        "input_main_street",
        "input_main_street_number",
    )
    with read_csv_rows(search_input) as (headers, reader):
        if "input_company_name" not in headers:
            raise ValueError(f"{search_input}: missing required column input_company_name")
        if "location_string" in headers:
            raise ValueError(f"{search_input}: already contains location_string")
        output_headers = list(headers) + ["location_string"]
        rows_seen = 0
        with open(remaining_output, "w", encoding="utf-8", newline="") as output_file:
            writer = csv.DictWriter(output_file, fieldnames=output_headers)
            writer.writeheader()
            for source_row_number, row in enumerate(reader, start=1):
                rows_seen = source_row_number
                if source_row_number <= completed_rows:
                    continue
                location_parts = []
                for field in location_fields:
                    value = (row.get(field) or "").strip()
                    if value and value.casefold() not in {"null", "none", "nan"}:
                        location_parts.append(value)
                writer.writerow(
                    {**row, "location_string": ", ".join(location_parts)}
                )
    if rows_seen < completed_rows:
        raise ValueError(
            f"{search_input}: checkpoint contains {completed_rows} rows, "
            f"but the input has only {rows_seen}"
        )
    print(
        f"Wrote {rows_seen - completed_rows} unsearched companies to {remaining_output}"
    )
    return remaining_output


def combine_outputs(paths, output_path):
    readers = []
    combined_headers = []
    try:
        for path in paths:
            input_file = open(path, "r", encoding="utf-8", newline="")
            reader = csv.DictReader(input_file)
            if not reader.fieldnames:
                input_file.close()
                raise ValueError(f"{path}: output file has no header")
            readers.append((input_file, reader))
            for field in reader.fieldnames:
                if field not in combined_headers:
                    combined_headers.append(field)

        with open(output_path, "w", encoding="utf-8", newline="") as combined_file:
            writer = csv.DictWriter(combined_file, fieldnames=combined_headers)
            writer.writeheader()
            for _, reader in readers:
                writer.writerows(reader)
    finally:
        for input_file, _ in readers:
            input_file.close()
    print(f"Wrote {output_path}")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Match and search Veridion companies from three input files."
    )
    parser.add_argument("--legal-input", help="Legal-name CSV or TSV")
    parser.add_argument(
        "--commercial-input", help="Commercial-name CSV or TSV"
    )
    parser.add_argument("--search-input", help="Search CSV or TSV")
    parser.add_argument(
        "--prepare-unsearched-commercial",
        action="store_true",
        help="Save checkpointed search results and prepare unsearched rows for commercial matching",
    )
    parser.add_argument(
        "--commercial-output",
        help="Write commercial results to a separate CSV instead of commercial_matches.csv",
    )
    parser.add_argument(
        "--combine-files",
        nargs="+",
        help="CSV files to append into combined_results.csv",
    )
    parser.add_argument(
        "--only",
        choices=("legal", "commercial", "search"),
        help="Process only this input; combine outputs if all three are present",
    )
    parser.add_argument("--output-dir", default="output", help="Output directory")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.prepare_unsearched_commercial:
        if not args.search_input:
            raise ValueError(
                "--search-input is required with --prepare-unsearched-commercial"
            )
        output_dir = Path(args.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        prepare_unsearched_commercial_input(args.search_input, output_dir)
        return

    input_paths = {
        "legal": args.legal_input,
        "commercial": args.commercial_input,
        "search": args.search_input,
    }
    if args.only:
        if not input_paths[args.only]:
            raise ValueError(f"--{args.only}-input is required when using --only")
        selected_inputs = [args.only]
    else:
        missing_inputs = [
            f"--{name}-input" for name, path in input_paths.items() if not path
        ]
        if missing_inputs:
            raise ValueError(
                "Provide all three input files, or use --only with one input: "
                + ", ".join(missing_inputs)
            )
        selected_inputs = ["legal", "commercial", "search"]

    if args.commercial_output and args.only != "commercial":
        raise ValueError("--commercial-output can only be used with --only commercial")
    if args.commercial_output and not args.combine_files:
        raise ValueError("--commercial-output requires --combine-files")

    client_id = os.environ.get("VERIDION_CLIENT_ID")
    client_secret = os.environ.get("VERIDION_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise ValueError(
            "Set VERIDION_CLIENT_ID and VERIDION_CLIENT_SECRET environment variables"
        )

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_paths = [
        output_dir / "legal_matches.csv",
        output_dir / "commercial_matches.csv",
        output_dir / "search_results.csv",
    ]
    output_by_name = dict(zip(("legal", "commercial", "search"), output_paths))
    if args.commercial_output:
        output_by_name["commercial"] = Path(args.commercial_output)
    operation_by_name = {
        "legal": "legal_match",
        "commercial": "commercial_match",
        "search": "search",
    }
    token_provider = TokenProvider(client_id, client_secret)
    for name in selected_inputs:
        process_input(
            operation_by_name[name],
            input_paths[name],
            output_by_name[name],
            token_provider,
        )

    merge_paths = (
        [Path(path) for path in args.combine_files]
        if args.combine_files
        else output_paths
    )
    missing_outputs = [str(path) for path in merge_paths if not path.is_file()]
    if missing_outputs:
        if not args.only or args.combine_files:
            raise ValueError(
                "Cannot combine results; missing output file(s): "
                + ", ".join(missing_outputs)
            )
        print(
            "Skipping combined output; missing output file(s): "
            + ", ".join(missing_outputs),
            file=sys.stderr,
        )
    else:
        combine_outputs(merge_paths, output_dir / "combined_results.csv")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
