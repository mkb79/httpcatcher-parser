# Contributing to httpcatcher-parser

Thank you for your interest in contributing! 🎉  
This project is under the **AGPL-3.0-only** license. Please make sure you are comfortable with its terms before contributing.

---

## Development setup

- Python **3.11–3.15** supported
- Package manager: [`uv`](https://docs.astral.sh/uv/)

### Clone and install

```bash
git clone https://github.com/mkb79/httpcatcher-parser.git
cd httpcatcher-parser
uv sync
```

### Run in dev mode

```bash
uv run hc-parser ./samples/input.session --report-gaps
uv run hc-har ./samples/input.session --outfile out.har --include-payload
```

---

## Coding standards

- **Language:** English only (code, comments, docstrings)
- **Docstrings:** [Google style](https://google.github.io/styleguide/pyguide.html#38-comments-and-docstrings)
- **Formatting/Linting:** [ruff](https://docs.astral.sh/ruff/) recommended

Run the unit tests and formatting checks from the project root.

```bash
uv run python -m unittest discover -s tests
uv run --extra mcp --extra dev python -m unittest discover -s tests
uv run --extra mcp --extra dev python -m pytest -q
uvx ruff check src tests benchmarks
uvx ruff format --check src tests benchmarks
```

The second command also tests the optional SQLite index, management CLI and MCP server over stdio. The third command runs the same tests through pytest. The tests use synthetic sessions and temporary data directories.

---

## Benchmark the optional index

Run `uv run --locked --extra mcp python benchmarks/index_queries.py /path/to/index.db` against a populated, current index. This opens a read-only connection and reports median query times after one warm-up per case. The page measurement includes the additional row used for pagination and an exact count. The other columns measure each query separately. The report also measures slices at both ends of the largest response, masked method and host pages and counts, public key lookups and a reference lookup when repeated observations exist. Keep session files available for external body reads. The analysis benchmarks select applicable examples from the index. They print tool names and timings only, skipping cases with no suitable sample. Use the same input files, Python and SQLite versions when comparing revisions. Keep private captures, database files and local benchmark results outside the repository.

## Submitting changes

1. Fork the repository and create a feature branch:
   ```bash
   git checkout -b feature/my-change
   ```
2. Make your changes (ensure code is PEP-compliant).
3. Add or update tests if applicable.
4. Commit with a clear message:
   ```bash
   git commit -m "Add HAR option to skip decompression"
   ```
5. Push and open a Pull Request.

---

## Reporting issues

- Use the [GitHub Issues](../../issues) tracker.
- Include:
  - Python version and platform
  - Exact CLI command used
  - Traceback or error log
  - A synthetic sample that reproduces the issue

---

## Legal

By submitting contributions, you agree that your code will be licensed under the same license as this project: **AGPL-3.0-only**.

---

Thank you for helping improve `httpcatcher-parser`! 🚀
