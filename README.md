# tidewrack

A lab-results application built to be broken on purpose, and the test system that has to notice. Chase Small's personal project.

The app, a DuckDB data pipeline and two services each carry named bugs that can be switched on. An answer key written apart from the code says what every result should show, and each bug must turn a named check red.

Everything runs on your own machine with synthetic data made by rule-based generators in this repository. It needs no containers, no hosted service and no network once the packages are installed.

## Start

```bash
make setup    # .venv and dependencies; needs Python 3.11 or later
make demo     # switches on each app bug in turn and names the check that caught it
```

| Command | What it does |
|---|---|
| `make run` | Starts the app at http://127.0.0.1:8000 |
| `make test` | Runs everything under `tests/` except the browser suite |
| `make e2e` | Runs the browser suite |
| `make break-it` | After you edit a file under `app/`: names the check that caught the edit, or says none did |
| `make critical-demo` | Holds, escalates and releases critical lab values against a timeline answer key |
| `make datagen-demo` | Infers a schema from sample data, generates from it and checks nothing was copied |
| `make data-demo` | Switches on each data-pipeline bug in turn |
| `make services-faults` | Switches on each service bug in turn |
| `make mutation-diff` | Mutates the lines a change touched and fails on a mutant no test notices |

`LRD_ENV=local LRD_FAULTS=<name> make run` starts the app with one bug on. `app/logic.py` lists the names.

## Layout

| Path | Contents |
|---|---|
| `app/` | The app: a FastAPI service and one web page |
| `generator/`, `oracles/` | Synthetic members, and the answer key the checks compare against |
| `datagen/` | Infers a schema from samples, generates data that follows it and checks for copied values |
| `dataplatform/` | The data pipeline, with its own planted bugs and data contracts |
| `services/` | A Python gateway and an ASP.NET Core imaging service, with a contract between them |
| `quality/`, `scripts/` | The fault runner, the diff mutation tool and the demos |
| `tests/` | API, browser, oracle, generator, pipeline and service suites |

[docs/critical-values.md](docs/critical-values.md) covers how a critical lab value is held, escalated and released.

## Status

Work in progress. The repository was cut down from a larger private one, and some tests still refer to parts that were left out.

## License

[MIT](LICENSE)
