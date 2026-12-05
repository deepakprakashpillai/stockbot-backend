# Upstox Market Data Feed V3

The vendored `MarketDataFeed.proto` is the file downloaded from
[the Upstox V3 asset URL](https://assets.upstox.com/feed/market-data-feed/v3/MarketDataFeed.proto)
on 21 November 2026. The local download metadata identifies that URL.
SHA-256 is `3e1c939dce2c83a3fef91405c5ca268dfa089aae973319f56685f12a5afcf612`.

Generation used `libprotoc 3.21.12` and the Google protobuf wrappers descriptor.
The backend locks protobuf 7.36.2 and declares `>=6.33.5,<8`. From this directory,
with the Google standard proto includes on the compiler path, regenerate with:

```sh
protoc -I . -I /path/to/protobuf/include --python_out=. --pyi_out=. MarketDataFeed.proto
```

The schema and generated files are left as supplied or generated. The decoder
builds a private descriptor pool to track scalar presence without changing field
numbers, types or the wire format. A default-valued scalar omitted by the sender
is indistinguishable from any other omitted scalar.

| Official path | Domain interpretation |
| --- | --- |
| `FeedResponse.type` | Status, initial snapshot, or live update |
| `FeedResponse.currentTs` | Packet time, Unix milliseconds. No book freshness inferred from it |
| `marketInfo.segmentStatus` | Per-segment provider status |
| `fullFeed.indexFF.ltpc`, `fullFeed.marketFF.ltpc` | Last price as a decimal, last-trade time as Unix milliseconds |
| `marketFF.marketLevel.bidAskQuote[0]` | Best bid and ask, both prices and quantities. No field-specific timestamp supplied |
| `marketFF.vtt`, `marketFF.oi` | Cumulative traded volume, open interest |
| `marketOHLC.ohlc` | Present in the schema. This decoder does not qualify it as a completed bar |

Prices use `Decimal(str(value))`. Receipt times come from the local socket
reader. Book fields from an LTP-only update retain their prior evidence.
Independent REST fixture fields follow the official V2 full-quotes example.

The [official Python SDK](https://github.com/upstox/upstox-python) advertises
an MIT license. Confirm the standalone asset's redistribution terms before
publishing it outside this local checkout. Provider recording and trading-trial
entitlements remain separate decisions.
