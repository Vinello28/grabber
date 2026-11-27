# Lessons Learned & Anti-Regression Rules

## Dataset & File Parsing
- Large datasets (>10GB up to 70GB+) CANNOT be loaded naively into RAM using `pandas.read_csv()` or `xml.etree.ElementTree.parse()`.
- Out-of-core engines (like DuckDB and Polars streaming) with spill-to-disk and projection/predicate pushdown must be used for tabular files (CSV, Parquet).
- For large XML files, streaming iterative parsing (`iterparse` or fast chunked streaming SAX) must be used, clearing elements immediately after processing (`elem.clear()`) to maintain flat O(1) memory consumption.
- Raw CSV files can have CRLF (`\r\r\n` or `\r\n`), quoted fields containing commas or quotes, and special characters. Parser must handle standard RFC 4180 quotes, delimiters, and varying column types gracefully.
- Cross-platform file paths (macOS, Windows, Linux) must use `pathlib.Path` or POSIX-compliant handling to avoid backslash escaping issues.

## Streamlit State & Database Lifecycle
- When caching database connections (`@st.cache_resource`) alongside user session states (`st.session_state`), server reloads or session reconnections can cause `st.session_state["schema"]` to remain while the database instance is reset or has no active views.
- **Rule**: Never assume `current_dataset` view is always registered. Always invoke `ensure_view_exists()` before executing queries, counts, distinct checks, or exports. If the view is missing, recreate it immediately from the active dataset path.

## Desktop File Picker Usability
- Requiring users to type or copy-paste file paths into text fields causes friction and typo errors.
- **Rule**: Implement native OS folder/file picker buttons (`tkinter` / `osascript` / `zenity`) allowing one-click selection directly from the system file explorer.

## Streamlit Widget State Across Dataset Switching
- Streamlit's `st.multiselect` and `st.selectbox` raise `StreamlitDefaultNotInOptionsError` or `StreamlitValueNotInOptionsError` if `default` or the widget's cached key in `session_state` contains any value not present in `options`.
- When switching between datasets with heterogeneous schemas (e.g., from a CSV with `ANNO` to an XML dataset lacking `ANNO`), column choices cached in session state will crash the application unless systematically purged or filtered.
- **Rule**:
  1. Always invoke a centralized lifecycle reset (`reset_dataset_ui_state()`) whenever the loaded dataset changes, clearing all schema-dependent keys (`selected_viewer_cols`, `viewer_cols_multiselect`, `sort_col_select`, `filter_entries`, dynamic widget keys `col_sel_*`, `agg_group_by_cols`, etc.).
  2. Implement defense-in-depth sanitization inside all UI components: sanitize `default` and `st.session_state[widget_key]` against `options` (e.g., `[c for c in saved if c in options]`) before rendering widgets.

## Parquet Globbing with Heterogeneous Schemas (`union_by_name`)
- In semi-structured conversions (such as streaming XML partitioned into chunked Parquet files), optional XML nodes (e.g., `<ATTO_CONCESSIONE>`) may only appear in specific chunks.
- DuckDB's default `read_parquet('.../**/*.parquet')` strictly checks for identical schemas across all globbed files, raising `Invalid Input Error: schema mismatch in glob: column ... could not be found` if any file lacks a column.
- Relative and absolute representations of the same directory path yield different MD5 hashes if hashed without normalization, causing cache misses.
- **Rule**:
  1. Always specify `union_by_name=true` in all `read_parquet(...)` expressions involving globs or file lists, enabling DuckDB to seamlessly union columns and populate missing fields with `NULL`.
  2. Always normalize paths with `Path(p).resolve()` before computing cache identifiers.
  3. Re-inspect schema metadata from the unified Parquet view after conversion to expose the complete union of discovered columns across all partitions.

## Text Search Sanitization, Smart Quotes, and Pagination Offset Recovery
- When users input search terms in text filters or global search, they often enclose terms in quotes (e.g. `"intelligenza"` or copy-paste text containing macOS typographic curly quotes `“`, `”`, `‘`, `’`). If passed directly to SQL `LIKE '%"val"%'`, the engine looks for literal quote characters, yielding 0 matching records.
- Multi-word phrases (e.g. `"intelligenza artificiale"`) fail strict single-substring matching when words are separated by extra whitespace or intervening text.
- If a user was browsing page $N > 1$ before applying a filter, DuckDB queries with `OFFSET (N-1) * page_size`. If the filtered result set contains fewer records than the offset, DuckDB returns an empty list, and the UI mistakenly displays "Nessun record trovato" even if matching rows exist.
- When an unindexed dataset is loaded, failing to drop the previous database view causes subsequent queries to execute against the old dataset.
- **Rule**:
  1. Always strip outer straight quotes (`"`, `'`), smart/curly quotes (`“`, `”`, `‘`, `’`, `«`, `»`, `` ` ``), and whitespace from text filter and global search inputs.
  2. Tokenize multi-word search terms into `AND` conjunctions (`LIKE '%word1%' AND LIKE '%word2%'`) for `CONTAINS` filters and global search.
  3. Proactively reset `current_page = 1` in session state whenever search or filter signatures change.
  4. Implement reactive offset recovery in `data_viewer`: if `total_rows > 0` and the page query returns 0 rows due to `offset > 0`, immediately re-execute with `offset = 0` to display page 1 without requiring additional user interaction.
  5. Explicitly execute `DROP VIEW IF EXISTS current_dataset` when connecting an unindexed dataset, preventing stale queries.

## Preservation of Dataset Root Path with Nested Directory Trees
- When a user loads a dataset containing nested subdirectories (e.g. `data/annihilation_test/2014_2015/...`), deriving `source_path` as `os.path.dirname(files[0])` erroneously collapses the dataset path to the first subfolder (`data/annihilation_test/2014_2015`).
- Consequently, downstream operations like XML-to-Parquet indexing rescan `schema.source_path`, converting only that first subfolder, completing very quickly, and falsely displaying "Indicizzazione completata!" while omitting the rest of the dataset.
- **Rule**:
  1. Never use `os.path.dirname(files[0])` for multi-file dataset source paths. Always use `os.path.commonpath(files)`.
  2. In `DuckDBEngine.connect_dataset(path)`, explicitly override `self.current_schema.source_path = path`, `file_count = len(files)`, and `total_size_bytes` to guarantee strict fidelity to the user's requested path.
  3. Always display total size and percentage in the progress bar during streaming conversions.

## Resilience to Interrupted / Partial Indexing and Permanent UI Controls
- When a user starts an indexing job and cancels or stops it midway, some Parquet partition files exist in the cache directory. If the UI checks only whether *any* parquet files exist, it assumes the dataset is fully indexed and permanently hides the indexing action button.
- **Rule**:
  1. Always compare the count of unique converted XML partitions with the total number of files in the dataset to detect partial indexing.
  2. If indexing is partial, display a clear warning with the exact count (e.g. `107 su 164 file convertiti`) and show a primary button to restart/complete indexing.
  3. If indexing is complete, always keep an expander or button available (`Re-indicizza da zero`) so the user can force a fresh indexing at any time.
  4. Support clean cache resets (`clean_cache=True`) before restarting interrupted jobs to avoid stale partial chunks.

## Streamlit Rerun Lifecycle, Eager Evaluation in dict.get(), and Pagination State
- In Streamlit, button clicks trigger an entire script rerun from line 1. Upstream components (such as `render_filter_battery`) execute before downstream components (such as `render_data_viewer`).
- In Python, `dict.get(key, default_expr)` eagerly evaluates `default_expr`. If `default_expr` indexes an empty list (e.g. `schema.columns[0].name`), it raises `IndexError: list index out of range` even when `key` exists in `dict`.
- When navigating pagination via next/previous buttons, widget state for `st.number_input` (e.g. `page_num_input`) must be updated in sync with `current_page` in `session_state`, otherwise the widget's old value can cause state bounce on rerun.
- **Rule**:
  1. Always guard UI components with `if not schema or not schema.columns: return ...` before attempting any column indexing or rendering.
  2. Never use direct list indexing in `dict.get(key, list[0])`. Always evaluate fallbacks lazily or with explicit guards: `first_col = schema.columns[0].name if schema.columns else ""` and `val = entry.get("column") or first_col`.
  3. Always synchronize paired input widgets (`page_num_input`) whenever programmatic navigation buttons (`⬅️ Precedente`, `Successiva ➡️`) modify the underlying state variable (`current_page`).

## Plan Verification & Explicit User Approval Before Implementation
- NEVER start modifying code, models, adapters, engines, or UI components without presenting the complete plan and receiving explicit approval from the user.
- When an audit is requested, the objective is to analyze, diagnose, and present the report with actionable remediation plans.
- **Rule**:
  1. Always strictly adhere to Task Management Step 2: **Verify Plan: Check in before starting implementation**.
  2. Complete the audit, summarize all findings with severity levels and trade-offs, and STOP immediately.
  3. Wait for the user to review, validate, adjust, or give explicit approval before making ANY modifications to codebase files.

## Dynamic Streamlit Widget Keys & Row Deletion Integrity
- When rendering dynamic lists of rows (like filter batteries) with widgets (`st.selectbox`, `st.text_input`), naming keys by array index (e.g. `col_{idx}`, `val_{idx}`) causes severe state corruption upon deletion: deleting element $k$ shifts element $k+1$ into index $k$, causing Streamlit to retain and display the deleted item's cached widget inputs on the surviving row.
- **Rule**: Always assign persistent UUIDs (`entry["id"] = str(uuid.uuid4())`) to list entries upon creation, and key all child widgets using that persistent ID (`f"col_{entry['id']}"`).

## Python 3.10/3.11 Backslash in f-String Incompatibility
- Python versions prior to 3.12 strictly forbid backslashes inside expressions within f-strings (e.g. `f"'{path.replace('\'', '\'\'')}'"` raises `SyntaxError: f-string expression part cannot include a backslash`).
- **Rule**: Always pre-escape strings into local variables before embedding them into f-strings: `escaped = path.replace("'", "''")` followed by `f"'{escaped}'"`.

## Engine Connection Lifecycle & Context Managers
- Leaving database connections (`DuckDBPyConnection`) unclosed relies entirely on garbage collection and process exit, risking locked temp directories and file descriptor leaks.
- In `DuckDBEngine.close()`, always explicitly close the connection and set `self.conn = None` so subsequent checks can reliably verify connection state.
- Implement `__enter__` (returning `Self`) and `__exit__` (calling `close()`) on engine instances to support clean `with DuckDBEngine() as engine:` workflows.

## Native UI Pickers in PyInstaller Bundles
- Excluding `tkinter` in PyInstaller spec files breaks cross-platform native file and folder pickers on Windows and Linux (`ModuleNotFoundError`).
- **Rule**: Never exclude `tkinter` in `grabber.spec` when native fallback file dialogs are utilized.

## Windows CLI Console Unicode (cp1252) & Build Scripts
- Non-ASCII emojis (`🔨`, `✅`, `⚡`) in console print statements crash with `UnicodeEncodeError: 'charmap' codec can't encode character` when executed on Windows CI runners or command prompts using default `cp1252`.
- **Rule**:
  1. Never use emojis in console stdout prints inside CLI build scripts, launcher scripts, or batch files. Use standard ASCII markers (`[BUILD]`, `[OK]`, `[INFO]`).
  2. Always add `sys.stdout.reconfigure(encoding='utf-8')` if available.
  3. Explicitly set `PYTHONIOENCODING="utf-8"` and `PYTHONUTF8="1"` in GitHub Actions workflows across all platforms.

## Packaged Executable Cache & Working Directory Independence
- Standalone executables (.exe, .app/dmg, Linux bundles) must never write cache or spillover files to relative paths (`.cache/`) based on `os.getcwd()`, as packaged apps often run in read-only directories or root (`/`), causing `PermissionError: [Errno 13]`.
- **Rule**: Always resolve OS-standard user cache paths (`~/Library/Caches` on macOS, `%LOCALAPPDATA%` on Windows, `~/.cache` on Linux) with an environment variable override (`GRABBER_CACHE_DIR`).

## Automated Release Version Synchronization from Git Tags
- Hardcoding `__version__ = "1.0.0"` in Python source files causes PyInstaller bundles to freeze stale version numbers even when built from Git tags (e.g. `v1.2.0`), which causes in-app updaters to immediately display false update notifications.
- **Rule**: Always automate version synchronization in the CI/CD pipeline before running PyInstaller (e.g. injecting `${GITHUB_REF_NAME#v}` into `src/core/version.py`), and provide a local Git fallback in the build script.

## Desktop App Loopback Binding, Localhost Resolution & Browser Health Check
- Hardcoding `server.address = "localhost"` breaks local desktop apps on both Windows and macOS:
  1. In Streamlit/Uvicorn, `"localhost"` binds exclusively to IPv4 `127.0.0.1`.
  2. Windows and macOS DNS resolvers prioritize IPv6 `::1`, causing Chromium (Edge, Chrome) and Safari to attempt connecting to `[::1]:<port>` where nothing is listening, returning "Access to localhost was denied" or connection failure.
  3. Windows Defender, corporate proxy/WPAD configurations, and VPNs frequently intercept or block HTTP requests directed to the FQDN `localhost` (`ERR_NETWORK_ACCESS_DENIED`), whereas raw IP `127.0.0.1` is universally bypassed.
  4. Streamlit CORS and XSRF protections are active by default and can block local WebSocket or asset requests with `HTTP 403 Forbidden`.
  5. Launching the browser immediately (`server.headless = False`) creates a race condition where the browser opens before Uvicorn has bound and started listening, showing a premature error page.
- **Rule**:
  1. Always bind desktop applications explicitly to numerical loopback `127.0.0.1` (`server.address = "127.0.0.1"` and `browser.serverAddress = "127.0.0.1"`).
  2. Always disable CORS and XSRF for standalone local desktop bundles (`server.enableCORS = False`, `server.enableXsrfProtection = False`).
  3. Never hardcode fixed ports: dynamically probe and allocate a free port on `127.0.0.1` (testing 8501..8550 with fallback to OS ephemeral port 0).
  4. Always run desktop Streamlit in headless mode (`server.headless = True`) and use a background thread to poll the healthcheck endpoint `http://127.0.0.1:<port>/_stcore/health` (bypassing proxies via `ProxyHandler({})`) before calling `webbrowser.open()`.
  5. Log critical startup crashes to `get_app_cache_dir() / "startup_error.log"` so errors in windowless (`console=False`) executables can be diagnosed.

## GitHub Pages Deployment: .nojekyll Flag & Remote Branch Synchronization
- When setting up a static GitHub Pages site under `/docs` (or root), GitHub Pages by default triggers a Jekyll build container if not configured otherwise.
- Jekyll attempts to load themes (e.g. `jekyll-theme-primer`), looks for SCSS stylesheets under `assets/css/style.scss`, and throws build errors if custom styles are present.
- If GitHub Pages source is configured to `/docs` in repository settings before the commit containing `/docs` is pushed to `origin/main`, the remote builder fails with `No such file or directory @ dir_chdir0 - /github/workspace/docs`.
- **Rule**:
  1. Always include an empty or comment file `.nojekyll` inside the `docs/` published root to completely bypass the Jekyll processing pipeline.
  2. Always stage, commit, and push the `/docs` directory to the remote branch on GitHub before enabling or triggering the GitHub Pages build.

## Streamlit In-Process Bootstrap: Flags Must Be Loaded Explicitly
- `streamlit.web.bootstrap.run(..., flag_options=...)` does NOT apply `flag_options`. The CLI (`streamlit run`) calls `bootstrap.load_config_options(flag_options)` first. Embedding Streamlit without it silently ignores `server.port`, `server.address`, CORS/XSRF and `global.developmentMode`.
- In a PyInstaller bundle Streamlit is not under `site-packages`, so `global.developmentMode` defaults to `True`: the frontend static routes are not mounted, so `GET /` returns 404 "Not Found" while `/_stcore/health` still answers `ok` (the health check passes and the browser opens a 404 page). This made the earlier loopback/port fixes ineffective on Windows and macOS.
- **Rule**:
  1. Always call `bootstrap.load_config_options(flag_options)` right before `bootstrap.run(...)` in `desktop_entrypoint.py`.
  2. A health check is not proof the UI is served: verify a packaged build by requesting `GET /` (expect 200) and a static asset, not only `/_stcore/health`.
  3. Never mark a packaging/startup fix done from unit tests alone: rebuild the bundle and run the real binary.

## Desktop App Presence (macOS Dock / Windows taskbar)
- A PyInstaller `.app` that only runs a Streamlit server and opens the system browser never registers with LaunchServices: the Dock icon vanishes seconds after launch while the process keeps running, so users think it "crashed" and cannot quit it.
- **Rule**: a desktop build must own a native window (pywebview). Streamlit needs the main thread (signal handlers) and so does Cocoa, so run the server in a child process of the same executable (`--serve`) and tie its lifetime to the GUI (terminate on close + parent-pid watchdog). Verify with `lsappinfo` / window list on the real bundle, not just `/_stcore/health`.


## HTTPS in frozen builds
- Mai affidarsi ai CA path di default di OpenSSL in un'app PyInstaller: puntano alla macchina di build. Usare sempre un contesto `ssl` con `certifi.where()` per ogni richiesta di rete.
- Non inghiottire gli errori di rete silenziosamente: "nessuna release" e "errore TLS" sono casi diversi per l'utente.

## Streamlit fragments con `run_every`
- Il timer di `st.fragment(run_every=N)` gira nel frontend (il server manda un `auto_rerun` con intervallo e `fragment_id`): un client WebSocket grezzo non vede aggiornamenti se non emula quel messaggio.
- **Rule**: dentro un frammento scrivere con `st.*` nel container in cui viene chiamato (`with st.sidebar:`), non con `st.sidebar.*`: il rerun sostituisce il contenuto del frammento ma accoda gli elementi scritti su container esterni.

## DuckDB CSV Scanner: Conflitto tra Newlines Quotate e `null_padding`
- Lo scanner parallelo di DuckDB per i file CSV suddivide i file in blocchi di byte arbitrari per la scansione concorrente tra thread worker.
- Se un file CSV contiene campi testuali multiriga (newline `\n` racchiusi tra apici `""`) ed è abilitato `null_padding=true` (necessario per non scartare righe con colonne omesse a fine riga), DuckDB solleva:
  `CSV Error: The parallel scanner does not support null_padding in conjunction with quoted new lines. Please disable the parallel csv reader with parallel=false`.
- **Rule**:
  1. Non disabilitare mai lo scanner parallelo (`parallel=false`) come default globale su tutti i file: i dataset CSV puliti devono continuare a sfruttare la massima velocità multi-core.
  2. Mantenere `parallel=None` (parallelo abilitato/auto) di default e implementare un meccanismo di fallback automatico trasparente:
     - In `CsvAdapter.inspect_schema` e in `DuckDBEngine._execute_sql`, intercettare l'eccezione specifica di conflitto e commutare dinamicamente a `parallel=false` solo per il dataset che genera l'errore, rieseguendo l'operazione al volo.
     - Resettare lo stato a `parallel=None` a ogni caricamento/cambio dataset in `connect_dataset` per garantire che i dataset successivi continuino a viaggiare alla massima velocità multi-core.

## Streamlit Tab Eager Execution & Memory Churn
- In Streamlit, `st.tabs` esegue il corpo di ogni tab ad ogni singolo rerun dello script principale, indipendentemente da quale tab sia attiva nel browser dell'utente.
- Se una tab contiene operazioni di lettura file I/O (es. `open(last_export_file, "rb").read()`), computazioni pesanti o query non cachate, queste vengono rieseguite anche quando l'utente sta solo cambiando pagina nella tabella o modificando un filtro in un'altra scheda.
- **Rule**:
  1. Non leggere mai eager in memoria file di export o dataset nei componenti UI; preparare il buffer di download solo on-demand su azione esplicita dell'utente.
  2. Isolare i sotto-pannelli ad alto carico interattivo con `@st.fragment`, usando `st.rerun(scope="fragment")` per limitare i rerun al componente isolato.

## Columnar Engine Vectorization & Type-Aware Projections
- Applicare trasformazioni uniformi su stringhe (es. `TRIM(CAST(col AS VARCHAR))`) su colonne numeriche, date o booleane distrugge l'accelerazione SIMD, i zonemaps min/max e i dizionari di DuckDB e Parquet, forzando una scansione e conversione completa riga per riga.
- **Rule**: Verificare sempre `col_meta.data_type` prima di costruire predicati o proiezioni: applicare `TRIM` o funzioni testuali esclusivamente su colonne di tipo `TEXT`, preservando tipi nativi per numerici, timestamp e booleani.

## PyInstaller Binary Stripping & Dynamic Library Linkage (Shared Objects / Dylibs)
- Filtrare manualmente librerie native condivise in PyInstaller (`a.binaries = [b for b in a.binaries if 'xxx' not in b[0].lower()]`) basandosi solo sul nome concettuale del componente è pericoloso: i moduli binari C++/Cython (come `pyarrow/lib.cpython-*.so`) sono compilati con dipendenze dirette a livello di linker dinamico (`LC_LOAD_DYLIB` su macOS, `DT_NEEDED` su Linux) verso librerie shared interne (es. `libarrow_substrait.dylib`).
- Se una dylib/so referenziata viene esclusa dal bundle, macOS `dyld` o Linux `ld.so` fallisce immediatamente con `ImportError: dlopen(...): Library not loaded: @rpath/...` al momento del caricamento del modulo Python.
- **Rule**:
  1. Prima di escludere qualsiasi binario da `a.binaries`, verificare SEMPRE con strumenti di analisi delle dipendenze (`otool -L` su macOS, `ldd` su Linux, `dumpbin` su Windows) che nessun modulo estensione `.so` / `.pyd` dipenda da esso.
  2. Non escludere MAI `libarrow_substrait` in quanto è una dipendenza diretta di `pyarrow/lib.cpython-*.so`.
  3. Mantenere sempre test automatici di regressione sul file di spec (`grabber.spec`) per prevenire reintroduzioni accidentali di filtri non verificati.

## Lazy Property De-lazification Traps in UI Components
- Quando un modello espone un accessor lazy (es. `QueryResult.rows` che converte un DataFrame/Table in `list[list[Any]]`), controlli di conteggio apparentemente innocui come `len(result.rows) == 0` forzano la materializzazione immediata dell'intera matrice di dati in oggetti Python nell'heap ad ogni ciclo di render.
- **Rule**:
  1. Fornire sempre una property leggera di cardinalità (es. `result.row_count` che legge `table.num_rows` o `len(df)` senza conversioni).
  2. Nei componenti UI verificare sempre `result.row_count == 0` invece di accedere a collezioni lazy pesanti.

## Streamlit Zero-Copy Apache Arrow Table Pipeline
- Passare un `pandas.DataFrame` a Streamlit costringe il runtime a scansionare e riconvertire il DataFrame in Apache Arrow IPC prima di inviarlo tramite WebSocket al client.
- DuckDB produce internamente vettori colonnari compatibili Arrow: l'uso di `cursor.to_arrow_table()` seguito da `st.dataframe(result.table)` consente un bypass diretto di Pandas, riducendo l'allocazione RAM del 97% e velocizzando il rendering di oltre 100x.
## macOS Application Bundle Packaging and Symlink Dereferencing (`zip -y`)
- I bundle macOS `.app` generati da PyInstaller archiviano le librerie native pesanti in `Contents/Frameworks/` e collegano `Contents/Resources/` e moduli cross-framework tramite **collegamenti simbolici (symlink)** interni.
- Il comando standard `zip -r` senza il flag `-y` (`--symlinks`) **dereferenzia** tutti i collegamenti simbolici convertendoli in copie fisiche complete. Questo duplica fino a 4 volte librerie massicce (es. 4 copie di `libarrow.2500.dylib` per 172 MB) e clona l'intera cartella Frameworks in Resources, facendo esplodere il bundle estratto da ~246 MB a oltre 716 MB.
- **Rule**:
  1. Usare SEMPRE il flag `-y` (`zip -r -y ...`) nei comandi di compressione di bundle macOS su script di build e CI/CD workflow (`build_releases.yml`).
  2. Per copiare o sincronizzare applicazioni `.app` localmente, usare sempre utility che preservano rigorosamente i symlink (`rsync -a` o `cp -a`), evitando copie cieche che dereferenziano i link simbolici.
## Pagination Re-scans on Unmaterialized Views and Result Table Caching
- Quando un dataset poggia su viste SQL virtuali (`CREATE VIEW ... AS SELECT * FROM read_csv(...)`), ogni singola richiesta di paginazione con `LIMIT / OFFSET` eseguita a valle riesegue la scansione integrale da zero del file fisico su disco. Se è presente una clausola `ORDER BY`, DuckDB deve scansionare ed esaminare l'intero file (es. 20M record / 14GB) ad ogni click di cambio pagina per calcolare l'offset.
- Caching scalare (`COUNT(*)` via filter fingerprint) non previene la ri-esecuzione di `SELECT ... LIMIT n OFFSET m`.
- **Rule**:
  1. Calcolare sempre un'impronta deterministica della query di base (`get_base_query_fingerprint()`) escludendo unicamente `LIMIT` e `OFFSET`.
  2. Materializzare i risultati della query di base in una tabella temporanea DuckDB (`CREATE OR REPLACE TEMP TABLE _active_query_cache AS ...`). Le richieste di paginazione successive estraggono unicamente lo slice richiesto in tempo sub-millisecondo (<1ms).
  3. Pulire sempre proattivamente la tabella temporanea (`DROP TABLE IF EXISTS ...`) al cambio dataset o chiusura connessione.
  4. Per file CSV di grandi dimensioni, offrire e supportare l'indicizzazione persistente in Parquet compresso (ZSTD), abbattendo sia la scansione iniziale sia l'uso di memoria I/O.

## Recompilation of Standalone Executable Bundles After Source Modifications
- In un'applicazione fornita come eseguibile desktop standalone (`dist/Grabber.app` o `Desktop/Grabber.app`), modificare i file sorgente in `src/` aggiorna solo l'ambiente di sviluppo e i test locali. L'eseguibile compilato contiene una copia congelata dei file sorgente (`Contents/Resources/src`).
- L'utente che lancia l'applicazione aprendo il file `.app` o cliccando sull'icona desktop eseguirà sempre la versione congelata precedentemente finché non viene rieseguito `build_executable.py`.
- **Rule**:
  1. Ogni volta che si completano modifiche a feature visibili, logica di engine, componenti UI o bugfix in un'applicazione con bundle desktop locale, non considerare il task concluso finché non viene ricompilato l'eseguibile (`build_executable.py`).
  2. Verificare sempre la presenza fisica dei file aggiornati dentro il bundle (`Contents/Resources/src/...`) e testare l'avvio del binario compilato.

## DuckDB View Catalog Blindness & Multi-Tier Parquet Cache Fallback
- `information_schema.tables` di DuckDB restituisce `True` per qualsiasi vista SQL registrata nel catalogo, anche quando i file Parquet fisici sottostanti sono stati eliminati da disco o dalla cache.
- Se il codice si fida solo dell'esistenza nel catalogo, la prima query a valle solleva `duckdb.IOException: No files found that match the pattern` mandando in crash l'applicazione.
- **Rule**:
  1. Mai fidarsi del solo `SELECT 1 FROM information_schema.tables`: eseguire sempre una verifica attiva e leggera (`SELECT 1 FROM current_dataset LIMIT 0`) per verificare che i file fisici esistano e siano leggibili.
  2. Implementare fallback automatico su 3 livelli: se la scansione della vista Parquet fallisce, intercettare `IOException` e ricollegare immediatamente il motore alla sorgente originaria del dataset (`connect_dataset(current_dataset_path)`), ripristinando in modo trasparente la scansione streaming da CSV senza interruzioni per l'utente.
  3. Quando la cache viene svuotata dall'interfaccia utente, invocare esplicitamente il ricollegamento del dataset attivo, aggiornare `st.session_state["schema"]` ed eseguire un rerun globale dell'applicazione.

## Nested Filter Groups & Boolean Logic UX (Notion / Airtable Model)
- Un selettore booleano globale unico `AND` / `OR` è cognitivamente rigido e distrugge le query analitiche composte: trasforma `(Anno = 2024) AND (Regione = Lazio OR Regione = Lombardia)` in un `OR` globale indifferenziato.
- Inoltre, impostare il default su `AND` per termini testuali separati da virgola (es. `Roma, Milano`) causa il fallimento della query (nessuna cella singola contiene contemporaneamente entrambe le città), generando confusione nell'utente.
- **Rule**:
  1. Strutturare i filtri dinamici in gruppi isolati (`FilterGroup`): ciascun gruppo gestisce la propria congiunzione interna (`AND` / `OR`), e i gruppi sono combinati tra loro tramite un operatore inter-gruppo con connettori visivi distinti.
  2. Per i filtri di testo a più termini (separati da virgola), impostare come default la logica `OR` ("Almeno uno") per elenchi di valori alternativi.
  3. Esporre sempre un'anteprima in linguaggio naturale in tempo reale (`build_human_readable_filter_summary`), rendendo evidente all'utente l'esatto criterio SQL applicato.

## PyInstaller Bytecode Optimization (`optimize=1`)
- In PyInstaller, `optimize=0` (default) compila i file `.pyc` con il set completo di istruzioni di asserzione di debug.
- L'uso di `optimize=2` (`-OO`) è pericoloso in quanto rimuove indiscriminatamente tutte le docstring (`__doc__`), mandando in crash librerie (come Streamlit, Pydantic, Click) che si basano su `__doc__` e introspezione per funzionare.
- **Rule**: Usare sempre `optimize=1` (`-O`) in `Analysis(...)`: rimuove le asserzioni di debug dal PYZ senza alterare le docstring o l'introspezione a runtime.

## Streamlit File Watcher in Desktop Standalone Bundles
- Il File Watcher di Streamlit monitora costantemente con thread in background (`watchdog` / `os.stat`) i file sorgente Python per il live-reload in fase di sviluppo.
- In un eseguibile standalone desktop (.app / .exe), i file sorgente sono congelati e immutabili. Mantenere il watcher attivo spreca cicli di CPU e memoria heap per tracciare file che non cambieranno mai.
- **Rule**:
  1. Disabilitare esplicitamente il file watcher negli eseguibili standalone impostando `"server.fileWatcherType": "none"` in `build_flag_options` (`desktop_entrypoint.py`).
  2. Mantenere il comportamento predefinito con live reload nel launcher da riga di comando (`run.py`) per preservare l'esperienza di sviluppo.

## Explicit Heap Memory Reclamation (`gc.collect()`) on Dataset Lifecycle
- Quando si alternano dataset di grandi dimensioni o si svuota la cache dei risultati, Python e il suo allocatore (pymalloc) possono trattenere pagine di heap e riferimenti ciclici a tabelle Arrow o dizionari di sessione deallocati.
- **Rule**: Invocare sistematicamente `gc.collect()` nei punti critici del ciclo di vita: al termine di `reset_dataset_ui_state()`, in `clear_query_cache()` e durante lo svuotamento manuale della cache in `render_cache_controls()`.

## Dataclass Transformation Safety (`dataclasses.replace`)
- Ricostruire istanze di dataclass per derivazione (es. `count_spec`, `export_spec`, `base_spec`) instanziando a mano i campi (`QuerySpec(filters=spec.filters, ...)`) introduce fragilità gravissime: ogni volta che il modello viene esteso con nuovi attributi (es. `filter_groups`, `filter_group_logic`), le istanze derivate perdono silenziosamente i nuovi dati.
- **Rule**: Usare sempre `dataclasses.replace(spec, limit=None, offset=None)` per generare specifiche di query derivate, garantendo che tutti i campi presenti e futuri vengano preservati intatti.

## Columnar Engine Zonemap Pushdown on Native Numeric Types
- Avvolgere colonne numeriche con funzioni di cast (es. `TRY_CAST("col" AS DOUBLE)`) nei predicati SQL (`=`, `!=`, `>`, `<`, `BETWEEN`) impedisce al motore colonnare (DuckDB / Parquet) di sfruttare le statistiche min/max dei file Parquet (zonemaps), forzando una scansione e conversione esaustiva riga per riga di tutti i row group.
- **Rule**:
  1. Esporre un helper di cardinalità e tipo nativo (`ColumnMeta.has_native_numeric_type()`).
  2. Emettere la colonna nuda (`"col" > 100.0`) quando il tipo di archiviazione DuckDB è già numerico nativo (`BIGINT`, `INTEGER`, `DOUBLE`, `FLOAT`, `DECIMAL`), preservando il pushdown completo dei predicati a livello di file Parquet.
  3. Mantenere `TRY_CAST` esclusivamente per colonne `VARCHAR` per preservare la tolleranza su dataset CSV grezzi e XML.

## Selective Materialization of Result Tables on Unfiltered Queries
- Materializzare l'intero dataset in una tabella temporanea (`CREATE TEMP TABLE _active_query_cache AS SELECT * FROM ...`) quando l'utente naviga un dataset senza filtri, senza ricerca, senza raggruppamento e senza ordinamento provoca una duplicazione e scansione I/O di decine di gigabyte del tutto inutile solo per mostrare le prime 50 righe.
- **Rule**: Se `not spec.has_filters_or_grouping and not spec.order_by`, eseguire lo slice paginato direttamente sulla vista con `LIMIT / OFFSET`, registrando comunque il fingerprint e il conteggio totale ed evitando la materializzazione della tabella temporanea.

## Zero-Copy PyArrow and Fetchall in Schema Inspection
- L'uso di `.fetchdf().iterrows()` durante l'ispezione della struttura dello schema (`DESCRIBE`) e per il campionamento righe converte i vettori C++ di DuckDB in oggetti Pandas DataFrame e tuple Python per ogni riga, sprecando tempo e memoria heap durante il caricamento del dataset.
- **Rule**:
  1. Usare `cursor.fetchall()` per query su metadati come `DESCRIBE`, iterando su tuple native C `(col_name, col_type, ...)`.
  2. Usare `cursor.to_arrow_table()` per il campionamento dati, estraendo campioni e cardinalità per i tipi categorici con operazioni colonnari native PyArrow (`chunk.drop_null().unique()`), eliminando il transito da Pandas.

## DuckDB 2.0 Cursor Consumption Before `.sql()`
- In DuckDB 2.0, lasciare un cursore aperto consumando parzialmente una query con `.fetchone()` provoca `ResourceInUseException` quando la stessa connessione esegue subito dopo `.sql(...)`; d'altro canto `conn.cursor()` separati non condividono il catalogo delle `TEMP TABLE`.
- **Rule**: Usare un helper centralizzato (`_fetch_one`) che consuma sempre con `.fetchall()` prima di invocare `.sql(...)` sulla medesima connessione proprietaria delle tabelle temporanee.

## De Morgan Negation in Multi-Term `NOT_CONTAINS`
- Negare separatamente i termini con l'operatore sbagliato inverte la semantica booleana (`NOT (A OR B)` richiede `NOT A AND NOT B`, mentre `NOT (A AND B)` richiede `NOT A OR NOT B`, gestendo esplicitamente i `NULL`).
- **Rule**: Applicare sempre la legge di De Morgan quando si negano espressioni multi-termine (`NOT_CONTAINS`) e coprire entrambi i rami (`AND`/`OR`) con test dedicati.

## Materialization Flag vs Truthiness on Selective Temp-Table Caching
- Basarsi sul fatto che il fingerprint dei filtri sia `"empty"` o non-vuoto fa saltare la rimaterializzazione quando si passa da una query filtrata a una non filtrata, restituendo risultati filtrati stantii dalla `_active_query_cache`.
- **Rule**: Tracciare lo stato effettivo della cache temporanea con un flag booleano dedicato (`_active_query_is_materialized`), distinguendo chiaramente il percorso diretto su sorgente dal percorso su tabella materializzata.

## Streamlit Widget Identity Stability & State Mutations
- Mutare in post-esecuzione una chiave associata a un widget già istanziato causa `StreamlitWidgetAlreadyInstantiatedError`; inoltre, passare `value=` dinamico a `st.text_input` senza `key=` cambia l'ID interno del widget al cambio di stato e scarta l'input utente successivo.
- **Rule**:
  1. Eseguire i reset completi dei filtri/widget tramite callback `on_click=` (prima del rerun del body).
  2. Dare sempre un `key=` esplicito ai `st.text_input` persistenti (come `dataset_path_input`) e aggiornare quella chiave soltanto prima della creazione del widget.

## Root `.txt` Files vs Subdirectory Datasets in `DatasetDetector`
- La presenza di file `README.txt` nella root di una cartella contenente dataset in sottocartelle (`2023/*.parquet`) non deve bloccare la discesa ricorsiva né far classificare la cartella come CSV testuale.
- **Rule**: Se la scansione di primo livello trova solo file `.txt` e sono presenti sottodirectory, ispezionare le sottocartelle e dare precedenza ai formati primari (`parquet`, `csv`, `xml`).

## Out-of-Process Native File Pickers
- Istanziare `tk.Tk()` dai thread worker di Streamlit provoca crash NSWindow/GUI su macOS e race condition cross-platform.
- **Rule**: Eseguire sempre i picker file/cartella nativi fuori processo (`osascript` su macOS, `zenity`/`kdialog` su Linux o sottoprocesso dedicati `--pick-folder`/`--pick-file`).

## CI Tag-Ref Guard in Build Version Sync
- Leggere `GITHUB_REF_NAME` senza controllare `GITHUB_REF_TYPE == "tag"` (o `refs/tags/`) sovrascrive `src/core/version.py` con nomi di branch (`main`) durante i normali run CI.
- **Rule**: Sincronizzare `__version__` solo da riferimenti tag espliciti e validati con `packaging.version.Version` + `git describe --tags --exact-match`.





## Campionamento ≠ garanzia per i codici con zeri iniziali
- L'inferenza dei tipi CSV (sniffer DuckDB `sample_size=100000` + hint su testa del file e 16 punti sparsi) è probabilistica: un solo codice con zero iniziale (P.IVA, CAP) fuori dai campioni fa dedurre `BIGINT` e lo zero viene perso **in silenzio** (il cast `'0123'→123` riesce, quindi il widening sugli errori di conversione non scatta). Riprodotto il 2026-11-20 con 300k righe.
- **Rule**: Non definire mai "sicura" un'inferenza dei tipi basata su campioni quando un errore comporta perdita di dati senza errore visibile. Distinguere sempre tipo *fisico* (perdita dati) e tipo *logico* (solo UI/filtri) e verificare il primo su tutti i valori, con una scansione vettoriale in DuckDB.

## Integrità Dati Scientifici, Localizzazione Numerica e Troncamenti Silenziosi
- `COALESCE(TRY_CAST(col AS DOUBLE), ...)` legge `'1.000'` (migliaia italiane) come `1.0` perché `TRY_CAST` accetta il punto come decimale; allo stesso modo `_DOT_DECIMAL_RE` su `'1.000'` bloccava `decimal_separator=','` su CSV europei. Inoltre DuckDB CSV sniffer arrotonda silenziosamente float tardivi (oltre le 100k righe) a `BIGINT` e casta ID >=19 cifre a `DOUBLE`.
- **Rule**:
  1. Verificare nella scansione full-file `all_varchar=true` anche float tardivi (forzare `DOUBLE`), ID >=19 cifre (forzare `VARCHAR`), e convenzione migliaia italiana (`locale='eu'`), senza mai cortocircuitare `'1.000'` a `1.0` quando la colonna usa formattazione europea.
  2. Non abilitare mai `PRAGMA preserve_insertion_order=false` su query paginate senza tie-breaker deterministico, e non accettare mai cache XML parziali senza `manifest.json` valido.
  3. Non permettere mai export con filtri ignorati attivi né esportazioni di aggregazioni/distinct troncate al limite UI senza avviso esplicito ed opzione completa; per Stata usare `FORCE_QUOTE` sulle colonne testo e fornire `stringcols(...)`.

## Persistenza Metadati Parquet, Precisione Decimale/HUGEINT e Stata Import
- **Persistenza `manifest.json` e disambiguazione numerica**:
  - Salvare in `manifest.json` (`column_metadata`, `eu_numeric_columns`, `long_int_columns`, `zero_padded_columns`, `widened_columns`) così la riconnessione da cache Parquet preserva `numeric_locale`, ID > 2^53 e tipi effettivi senza regressioni post-indicizzazione.
  - Nei CSV con `;`/`\t`/`|` evitare qualsiasi promozione a migliaia EU da un singolo punto (`1.200..1.209`) se non esistono virgole decimali o gruppi doppi (`1.000.000`), e verificare sempre sull'intera tabella che le colonne `VARCHAR` candidate `NUMERIC` mantengano >= 90% di valori numerici validi.
- **Precisione `DECIMAL(P,S)`, `HUGEINT`, XML/RNA e Stata**:
  - Su colonne `DECIMAL(P, S)`, non emettere mai letterali nudi con scala > `S` (es. `1e-7` su `DECIMAL(38,6)`): DuckDB allargherebbe la scala riducendo le cifre intere disponibili fino al crash per overflow. Quantizzare/filtrare per scala e intervallo esatti `[min_val, max_val]`.
  - Sommare importi XML/RNA con `Decimal(prec=50)` senza arrotondamenti arbitrari e senza sopprimere valori multi-componente o sotto-alberi generici; mantenere coerente `DataType.TEXT` per colonne codice (`is_code_like_column`) sia prima sia dopo l'indicizzazione Parquet.
  - Per i comandi Stata `import delimited` includere sempre `maxquotedrows(unlimited)`, compound quotes se il path contiene `"`, e inserire in `stringcols(...)` anche le colonne native/testo con interi `|v| > 2^53` o `HUGEINT`/`UHUGEINT`.
