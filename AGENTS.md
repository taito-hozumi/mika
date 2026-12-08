# mika development

- Keep runtime processing local. Never send recordings, transcripts, or conversation logs externally.
- Use synthetic inputs and temporary homes and data directories in tests and manual checks.
- Keep personal information, local data, and machine-specific paths out of the repository.
- Run `uv sync --locked --extra mcp` once, then check changes with `uv run pytest`, `uv run ruff check .`, and `uv run ruff format --check .`.
- A human manages remotes, pushes and publication.
