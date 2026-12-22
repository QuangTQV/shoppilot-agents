# Integration evidence

Empty on purpose: no real marketplace integration has been exercised yet (README → Integration status: all `mock`).

To mark a platform `sandbox-tested`, add a folder per platform with:

- `requests/` and `responses/`: recorded HTTP exchanges for every adapter method used, **with secrets, tokens,
  signatures and personal data removed** (replace with `<redacted>`).
- `README.md`: date, sandbox account type (no identifiers), adapter commit SHA, which contract tests were replayed
  against the recordings and their result.

`production-tested` additionally requires a dated note of which operations ran against a live shop and who approved it.
