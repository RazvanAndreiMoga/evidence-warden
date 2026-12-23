# shelf

A small client for a document server. It fetches documents by key and keeps the most recent ones
in memory, so that the same document is not fetched twice.

## Install

shelf needs Python 3.11 or newer and has no dependencies.

    pip install .

## Use

Set `SHELF_URL` to the address of the server, then:

    from shelf import Client, Settings

    client = Client(Settings.from_env())
    body = client.get("notes/today")

or, on the command line:

    shelf get notes/today

## Settings

| Variable | Meaning |
|---|---|
| `SHELF_URL` | Address of the server (required) |
| `SHELF_TIMEOUT` | Seconds to wait for the server |
| `SHELF_MAX_ENTRIES` | How many documents to keep in memory |
