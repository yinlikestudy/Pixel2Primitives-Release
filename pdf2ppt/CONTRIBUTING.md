# Contributing

Start with the setup in the README, then install the test dependencies.

```bash
python -m pip install -e '.[dev]'
python -m pytest -q tests/test_web_app.py
PDF2PPTX_TEST_LO=1 python -m pytest -q
```

Use Python 3.11 or later on Linux and run commands in the `pdf2ppt/` directory. The LibreOffice integration test exercises upload, cropping, slide generation and download. Some advanced CLI tests require Linux user namespaces. The optional downstream semantic tools are separate from this repository.

- Keep sample documents synthetic and deterministic. Include a regression test for changes to extraction or rendering.
- When geometry changes, compare the original selection with the rendered slide and check the native objects in the PPTX.
- Keep files supplied by users out of version control, including previews and diagnostic reports.
- Keep changes scoped. Web handlers belong in `web_app/`. The converter lives under `src/pdf2pptx_harness/`. Its command line entry point is `tools/pdf2pptx.py`.
- Avoid including private paths, uploaded papers, raw server logs or credentials in bug reports.
