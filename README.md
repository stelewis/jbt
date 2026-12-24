# jbt: Journal Build Tool

A reproducible build system for financial records.

`jbt` turns archived financial sources and versioned human decisions into reproducible financial records. It brings build-system discipline to Plain Text Accounting: preserve source facts, reconcile statements, track corrections, and regenerate ledgers and other outputs from declared inputs.

## Usage

`jbt` is pre-alpha. Follow the [quickstart](docs/user/quickstart.md) to initialize a workspace, import synthetic checking, card, and brokerage statements, reconcile balances, and build Beancount and analytical outputs.

```bash
jbt init --root ./finances
jbt import --root ./finances ~/Downloads/statement.ofx
jbt build  --root ./finances --beancount
jbt review --root ./finances
jbt fix <txn-id> --root ./finances --category expenses --reason "Checked receipt"
```

## Documentation

Start with [docs/index.md](docs/index.md).

- [Project overview](docs/user/about.md)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup and checks.

## Security

Do not use real financial records in bug reports or public test cases. Report security issues privately using [SECURITY.md](SECURITY.md).

## License

Licensed under the Apache License, Version 2.0.
