# Veridion company lookup scripts

This command-line script reads separate legal-name, commercial-name, and search
CSV/TSV files, authenticates with Veridion using OAuth client credentials, and
writes one output row per API match. It can also combine selected result files
by appending them.

## Requirements

- Python 3.9 or later
- Veridion client credentials with API access

Set credentials in your shell; do not put them in the input files or source
code:

```sh
export VERIDION_CLIENT_ID="your-client-id"
export VERIDION_CLIENT_SECRET="your-client-secret"
```

The script sends these credentials to `https://auth.veridion.com/oauth2/token`
using HTTP Basic authentication and the `client_credentials` grant with scope
`api:use`. It reads `access_token` and, when provided, `expires_in` from the
token response (defaulting to 3600 seconds). Tokens are cached and refreshed
60 seconds before expiry. If an API request still receives HTTP 401, the script
refreshes the token and retries that request once. Credentials are read from
environment variables and are not written to output files.
API requests are paced at no more than two per second. HTTP 429 responses are
retried up to five times, honoring the server's `Retry-After` header when
available and otherwise using exponential backoff.
Read timeouts are retried up to three times with increasing delays before the
row is reported as failed.

## Input columns

The input can be comma-separated CSV, tab-separated TSV, or semicolon-separated.
Headers must match these names:

- Legal-name and commercial-name files: `input_company_name` and
  `location_string`
- Search file: `input_company_name` and `input_main_country_code`

Other columns are retained in the output rows. Matching sends the company name
in the selected legal/commercial-name identifier and `location_string` as
`address_txt`. Search uses `input_company_name` as a `company_name` match and
filters by `input_main_country_code`.

## Run

```sh
python3 company_lookup.py \
  --legal-input legal_names.csv \
  --commercial-input commercial_names.csv \
  --search-input companies_to_search.csv \
  --output-dir output
```

To rerun only one input, use `--only` and provide just its input file. For
example, to rerun search after a rate-limit failure:

```sh
python3 company_lookup.py \
  --only search \
  --search-input companies_to_search.csv \
  --output-dir output
```

Use the same output directory as the original run. The script processes only
the selected input and rebuilds `combined_results.csv` from the three result
files if they are all present; otherwise it reports which outputs are missing
and skips the combined file.

After each completed input row, progress is saved beside its result as a
`.checkpoint.jsonl` file. If processing fails, rerun the same command with the
same input and output directory; completed rows are reused and processing
continues from the next row. Checkpoints are removed after the output is
successfully written. A checkpoint is tied to the input file's path and
metadata, so changing the input requires removing its checkpoint to start over.

## Use saved search results and match remaining companies

When a search run stops with a checkpoint, save its completed results and
create a commercial-match input containing only unsearched rows:

```sh
python3 company_lookup.py \
  --prepare-unsearched-commercial \
  --search-input companies_to_search.csv \
  --output-dir output
```

This writes `search_results.csv` from the saved checkpoint and creates
`companies_not_searched_commercial.csv`. The new file retains the original
search columns and adds `location_string`, joined from non-empty main address
fields with commas.

After Veridion matching quota is available, run the remaining rows through
commercial-name matching, save to a separate file, and combine the four result
files:

```sh
python3 company_lookup.py \
  --only commercial \
  --commercial-input output/companies_not_searched_commercial.csv \
  --commercial-output output/commercial_matches_unsearched.csv \
  --combine-files \
    output/legal_matches.csv \
    output/commercial_matches.csv \
    output/search_results.csv \
    output/commercial_matches_unsearched.csv \
  --output-dir output
```

The output directory contains:

- `legal_matches.csv`
- `commercial_matches.csv`
- `search_results.csv`
- `commercial_matches_unsearched.csv` (when matching the remaining search rows)
- `combined_results.csv`

Each result file includes the original input columns, the operation, source row
number, match index, and API response fields flattened into columns prefixed
with `api.`. Nested objects become dotted column names, such as
`api.result.match_details.confidence_score`; arrays remain compact JSON text in
their own column. Multiple API results produce multiple rows, each with its
corresponding `api.result.*` fields. An input with no matches still produces
one row with response metadata and blank result fields. The combined file
appends the three result files and leaves columns blank when they do not apply
to a particular input type.

## Test

```sh
python3 -m unittest
```
