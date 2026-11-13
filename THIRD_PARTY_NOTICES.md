# Third-party components

The following browser libraries are included in the source repository. Their
licenses apply to those files independently of the licensing of Codex Prover.

- **MathJax 3.2.2**, `app/static/mathjax/`: Apache License 2.0.
  [Upstream](https://github.com/mathjax/MathJax/tree/3.2.2),
  [included license](app/static/mathjax/LICENSE),
  [distribution record](app/static/mathjax/UPSTREAM.txt).
- **Mozilla PDF.js 6.5.438**, legacy generic distribution,
  `app/static/pdfjs/`: Apache License 2.0, with additional component/font notices
  retained in its `web/` subdirectories.
  [Upstream](https://github.com/mozilla/pdf.js/releases/tag/v6.5.438),
  [included license](app/static/pdfjs/LICENSE),
  [distribution record](app/static/pdfjs/UPSTREAM.txt).

Python dependencies are installed separately from `app/requirements.txt` and
retain their own licenses. The Codex executable is installed separately and is
not included in this repository.
