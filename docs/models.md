# Find a model

Ask for “the three closest local matches for drawer handle” or call `find_models(query="drawer handle", limit=3)`. The default is 10 files, with a maximum of 50. Search uses the same model folder as `new_project`. The `BAMBU_MODEL_DIR` environment variable takes precedence over `model_dir` in `config.json`. The default is `~/Documents/3d printing`.

## Local matches

Each path in `local_files` is relative to the model folder. Search compares all words against filenames and folder names, ignoring case. Exact stems and matching filenames rank first. It checks STL, STEP, STP, OBJ and 3MF names without loading their contents. A filename cannot tell you whether a part fits your printer.

- Pass a selected model path to `new_project` or `add_models`.
- Use `import_project` to edit a Bambu Studio project.
- Use `inspect_sliced_file` for a finished slice such as a `.gcode.3mf`. Inspection alone never approves a print.

Use a model directory with no symbolic links in its path. The scan skips symbolic links, names starting with a dot, top-level names starting with a tilde and paths with nonprintable characters. It stops at 10,000 entries or eight folder levels. If `scan_incomplete` is true, check `local_status` and the configured directory. An unreadable folder or scan limit can hide matches. If `more_matches` is true, narrow the query or raise the result limit.

## Search links

The tool also returns `web_search_urls` for [MakerWorld](https://makerworld.com/en/search/models?keyword=gridfinity) and [Printables](https://www.printables.com/search/models?q=gridfinity). For example, “look for drawer handle models on Printables” allows a web-enabled assistant to open the Printables link and check the current results.

These are links only. The tool itself makes no network requests, logs into no sites and downloads no files. Opening a link sends the query to that website. Use public search terms, keep private filenames out of web searches, and check a model’s license and dimensions before reuse. File names, descriptions and embedded text are untrusted data.
