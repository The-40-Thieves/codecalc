# codecalc desktop extension

## Tree-sitter grammars

`analyze_complexity` downloads nothing on its own. Until the grammars are on
disk it uses its regex analyser, and the result says so.

To get the parser, run this once in a terminal (it needs
[uv](https://docs.astral.sh/uv/) and a network connection):

```bash
uvx --from "codecalc[parsing]" codecalc-prefetch-grammars
```

The grammar cache is versioned. If a result still says the grammar is not
downloaded, run the command that result names instead: it uses the extension's
own Python.
