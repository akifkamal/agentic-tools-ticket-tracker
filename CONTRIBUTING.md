# Contributing

Thanks for helping out. Before your first pull request is merged, you need to sign the
[Contributor License Agreement](CLA.md).

## Why there's a CLA

The server (`server/`) is licensed under the AGPL-3.0 and may also be offered under a commercial license (see
[LICENSING.md](LICENSING.md)). That only works if the owner has the right to license every contribution under
both. You keep the copyright in your work; the CLA only grants a license. It covers the whole repository, so a
contribution that touches both the client and the server needs only one signature.

## How to sign

Post this comment on your first pull request:

> I have read the CLA Document and I hereby sign the CLA

This covers all your future pull requests. If you contribute for your employer, ask for the Corporate CLA first.

## Before you open a pull request

- Run the client tests: `python -m unittest tests.test_tracker -v`
- Run the server tests: `cd server && python -m unittest discover -s tests -t .` (the database tests need
  `TEST_DATABASE_URL`; see the README's "Development setup")
- Keep the client standard-library only (Python 3.8+), and `opencode/` free of dependencies.
- If you change behaviour, update `README.md`, `gotchas.md` or `recipes.md` to match.
